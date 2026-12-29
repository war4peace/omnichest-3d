"""Packs gone from the share.

A pack whose folder a reading finds absent - deleted on the share, or
moved out of every library - is marked, listed for an admin while its
folder is still absent, and forgotten only when the admin confirms.
Never by itself, never for a library that is not there, and never a pack
moved by hand since the last reading, which the next reading carries
instead."""

from __future__ import annotations

import os
import threading

import pytest
from fastapi.testclient import TestClient

from tests.unit import folding
from tests.unit.test_forget_library import MODELS, STL_LIB, _library, _rows_of, _share
from tests.unit.test_library_writers import _conn
from tests.unit.test_thumbnailing import _write_cube_stl
from tests.unit.test_webui_import import _csrf, _wait
from omnichest3d import library_db, library_folders
from omnichest3d.execution import forget_library as forget_mod
from omnichest3d.execution import gone_packs as gone_mod
from omnichest3d.execution.forget_library import forget_library
from omnichest3d.execution.gone_packs import GoneRefused, forget_gone_packs, gone_listing
from omnichest3d.execution.reconcile import reconcile_library
from omnichest3d.webui import library_lock as lib_lock
from omnichest3d.webui import routes_admin_libraries
from omnichest3d.webui.app import create_app
from omnichest3d.webui.job_payloads import ForLibrary
from omnichest3d.webui.pipeline_jobs import ProgressSnapshot
from omnichest3d.webui.auth import hash_password
from tests.said import said_by


def _pack(conn, name: str):
    return conn.execute("SELECT * FROM packs WHERE display_name = ?", (name,)).fetchone()


def _marks(config) -> dict[str, str | None]:
    conn = _conn(config)
    try:
        return {row["display_name"]: row["missing_since"] for row in conn.execute("SELECT * FROM packs")}
    finally:
        conn.close()


def _listing(config, category: str | None = None):
    conn = _conn(config)
    try:
        return gone_listing(conn, library_folders.folder(conn, MODELS), category=category)
    finally:
        conn.close()


def _gone(tmp_path, config, *names: str) -> None:
    """The packs `names` deleted on the share - their folders moved out of
    every library, so a test can put one back - and a reading after."""
    aside = tmp_path / "aside"
    aside.mkdir(exist_ok=True)
    for name in names:
        folder = next((tmp_path / "Models").glob(f"*/{name}"))
        folder.rename(aside / name)
    reconcile_library(config)


def _ids(config, *names: str) -> list[int]:
    conn = _conn(config)
    try:
        return [_pack(conn, name)["id"] for name in names]
    finally:
        conn.close()


# --- a reading marks them ---


def test_a_reading_marks_a_pack_gone_and_unmarks_it_once_it_is_back(tmp_path):
    config = _library(tmp_path)
    assert set(_marks(config).values()) == {None}

    _gone(tmp_path, config, "Dragon")
    first = _marks(config)
    reconcile_library(config)
    second = _marks(config)
    (tmp_path / "aside" / "Dragon").rename(tmp_path / "Models" / "Cat" / "Dragon")
    reconcile_library(config)

    assert first["Dragon"] is not None
    assert {name: mark for name, mark in first.items() if name != "Dragon"} == dict.fromkeys(
        ("Elf", "Wyvern", "Hound")
    )
    # Since the reading that first found it gone: a later one does not
    # move the date on.
    assert second["Dragon"] == first["Dragon"]
    assert _marks(config)["Dragon"] is None


def test_a_dry_run_marks_nothing(tmp_path):
    config = _library(tmp_path)
    (tmp_path / "Models" / "Cat" / "Dragon").rename(tmp_path / "Dragon")

    result = reconcile_library(config, dry_run=True)

    assert any("Dragon" in line for line in result.missing_on_disk)
    assert _marks(config)["Dragon"] is None


def test_a_folder_that_cannot_be_looked_at_keeps_what_it_had(tmp_path, monkeypatch):
    config = _library(tmp_path)
    _gone(tmp_path, config, "Dragon")
    marked = _marks(config)["Dragon"]
    (tmp_path / "aside" / "Dragon").rename(tmp_path / "Models" / "Cat" / "Dragon")
    real_stat = os.stat

    def refused(path, *args, **kwargs):
        if str(path).endswith("/Dragon"):
            raise PermissionError(13, "Permission denied", str(path))
        return real_stat(path, *args, **kwargs)

    monkeypatch.setattr(os, "stat", refused)
    reconcile_library(config, folder_id=MODELS)
    monkeypatch.undo()

    assert _marks(config)["Dragon"] == marked


def test_a_pack_carried_by_a_later_reading_is_gone_no_more(tmp_path):
    """Moved out of the library and back under another name: gone at the
    first reading, carried by the second."""
    config = _library(tmp_path)
    _gone(tmp_path, config, "Hound")
    assert _marks(config)["Hound"] is not None

    (tmp_path / "aside" / "Hound").rename(tmp_path / "Models" / "Dog" / "Hound, painted")
    result = reconcile_library(config)

    assert result.moved and _marks(config)["Hound, painted"] is None


def test_a_library_that_is_not_there_marks_nothing(tmp_path):
    config = _library(tmp_path)
    (tmp_path / "Models").rename(tmp_path / "Models-elsewhere")
    (tmp_path / "Models").mkdir()

    result = reconcile_library(config)

    assert result.unavailable and set(_marks(config).values()) == {None}


# --- listed while its folder is absent ---


def test_listed_while_its_folder_is_absent_with_what_is_attached_to_it(tmp_path):
    config = _library(tmp_path)
    _gone(tmp_path, config, "Dragon")

    listing = _listing(config)

    assert [row["display_name"] for row in listing.packs] == ["Dragon"]
    row = listing.packs[0]
    assert (
        row["model_count"], row["thumbnail_count"], row["favorite_count"], row["wishlist_count"],
        row["tag_count"], row["chosen_cover"], row["print_jobs"],
    ) == (3, 3, 1, 1, 1, 1, 1)
    assert listing.by_category == [("Cat", listing.packs)]
    assert (listing.came_back, listing.unreadable, listing.unavailable) == (0, [], None)


def test_a_folder_back_on_the_share_is_not_listed(tmp_path):
    config = _library(tmp_path)
    _gone(tmp_path, config, "Dragon")
    (tmp_path / "aside" / "Dragon").rename(tmp_path / "Models" / "Cat" / "Dragon")

    listing = _listing(config)

    assert listing.packs == [] and listing.came_back == 1
    assert _marks(config)["Dragon"] is not None  # the page writes nothing


def test_a_pack_moved_by_hand_since_the_last_reading_is_not_listed(tmp_path):
    """Its folder is absent too, but no reading has seen it: the next one
    carries it, so it must not be forgotten first."""
    config = _library(tmp_path)
    (tmp_path / "Models" / "Dog" / "Hound").rename(tmp_path / "Models" / "Cat" / "Hound")

    assert _listing(config).packs == []


def test_a_folder_that_cannot_be_looked_at_is_not_listed(tmp_path, monkeypatch):
    config = _library(tmp_path)
    _gone(tmp_path, config, "Dragon", "Hound")
    real_lstat = os.lstat

    def refused(path, *args, **kwargs):
        if str(path).endswith("/Hound"):
            raise PermissionError(13, "Permission denied", str(path))
        return real_lstat(path, *args, **kwargs)

    monkeypatch.setattr(gone_mod.os, "lstat", refused)
    listing = _listing(config)
    monkeypatch.undo()

    assert [row["display_name"] for row in listing.packs] == ["Dragon"]
    assert [name for name, _ in listing.unreadable] == ["Hound"]


def test_nothing_is_listed_for_a_library_that_is_not_there(tmp_path):
    config = _library(tmp_path)
    _gone(tmp_path, config, "Dragon")
    (tmp_path / "Models").rename(tmp_path / "Models-elsewhere")
    (tmp_path / "Models").mkdir()

    listing = _listing(config)

    assert listing.packs == []
    assert listing.unavailable.startswith("“Models” is not there (")
    assert "is empty, but the library holds 3 packs" in listing.unavailable


def test_a_category_lists_its_own(tmp_path):
    config = _library(tmp_path)
    _gone(tmp_path, config, "Dragon", "Hound")

    assert [row["display_name"] for row in _listing(config).packs] == ["Dragon", "Hound"]
    assert [row["display_name"] for row in _listing(config, "Dog").packs] == ["Hound"]
    assert [category for category, _ in _listing(config).by_category] == ["Cat", "Dog"]


# --- forgotten on confirmation ---


def test_forgetting_takes_every_row_the_pop_up_named_and_nothing_of_another_pack(tmp_path):
    config = _library(tmp_path)
    _gone(tmp_path, config, "Dragon", "Hound")
    conn = _conn(config)
    try:
        named = [_pack(conn, "Dragon")["id"], _pack(conn, "Hound")["id"]]
        models = [r[0] for r in conn.execute(
            f"SELECT id FROM models WHERE pack_id IN ({','.join('?' * len(named))}) ORDER BY id", named
        )]
        kept = [_pack(conn, name)["id"] for name in ("Wyvern", "Elf")]
        kept_models = [r[0] for r in conn.execute(
            f"SELECT id FROM models WHERE pack_id IN ({','.join('?' * len(kept))}) ORDER BY id", kept
        )]
        before_kept = _rows_of(conn, kept, kept_models)
        summary = library_db.gone_summary(conn, named)
    finally:
        conn.close()

    result = forget_gone_packs(config, MODELS, named, who="one")

    conn = _conn(config)
    try:
        assert {table: rows for table, rows in _rows_of(conn, named, models).items() if rows} == {}
        assert _rows_of(conn, kept, kept_models) == before_kept
        assert library_db.count_orphaned_images(conn) == 0
        assert "tag2" in library_db.tag_names(conn)  # the names stay
        unlinked = conn.execute(
            "SELECT o.link_state FROM print_job_objects o JOIN print_jobs j ON j.id = o.print_job_id "
            "WHERE j.path IN (?, ?)",
            [f"/prints/{pack}.gcode" for pack in named],
        ).fetchall()
    finally:
        conn.close()
    assert [row[0] for row in unlinked] == ["unmatched", "unmatched"]
    assert (result.packs, result.models, result.files) == (
        summary["pack_count"], summary["model_count"], summary["file_count"]
    ) == (2, 4, 4)
    assert (result.total, result.kept, result.left) == (2, 0, 0)
    assert result.summary().startswith("Forgot 2 packs missing from “Models”: 4 models and 4 indexed files are out")


def test_the_pop_up_counts_what_goes(tmp_path):
    config = _library(tmp_path)
    _gone(tmp_path, config, "Dragon", "Hound")
    conn = _conn(config)
    try:
        summary = library_db.gone_summary(conn, [_pack(conn, "Dragon")["id"], _pack(conn, "Hound")["id"]])
    finally:
        conn.close()

    assert dict(summary) == {
        "pack_count": 2,
        "model_count": 4,
        "model_bytes": summary["model_bytes"],
        "file_count": 4,
        "thumbnail_count": 4,
        "chosen_cover_count": 2,
        "tag_link_count": 2,
        "tag_count": 1,
        "favorite_count": 2,
        "favorited_by": 1,
        "wishlist_count": 2,
        "wishlisted_by": 1,
        "print_jobs": 2,
        "category_count": 2,
    }
    assert summary["model_bytes"] > 0


def test_the_share_is_not_touched(tmp_path):
    config = _library(tmp_path)
    _gone(tmp_path, config, "Dragon")
    before = _share(tmp_path / "Models"), _share(tmp_path / "aside")

    forget_gone_packs(config, MODELS, _ids(config, "Dragon"))

    assert (_share(tmp_path / "Models"), _share(tmp_path / "aside")) == before


def test_only_the_packs_named_go(tmp_path):
    config = _library(tmp_path)
    _gone(tmp_path, config, "Dragon", "Hound")

    result = forget_gone_packs(config, MODELS, _ids(config, "Dragon"))

    assert result.packs == 1 and set(_marks(config)) == {"Elf", "Wyvern", "Hound"}


def test_a_pack_whose_folder_came_back_is_kept(tmp_path):
    config = _library(tmp_path)
    _gone(tmp_path, config, "Dragon", "Hound")
    named = _ids(config, "Dragon", "Hound")
    (tmp_path / "aside" / "Hound").rename(tmp_path / "Models" / "Dog" / "Hound")

    result = forget_gone_packs(config, MODELS, named)

    assert (result.packs, result.kept) == (1, 1)
    assert "Hound" in _marks(config) and "Dragon" not in _marks(config)
    assert "1 was kept: back on the share" in result.summary()


def test_a_pack_not_marked_gone_is_never_forgotten(tmp_path):
    """An id the form carries that no reading found gone - a pack moved by
    hand since, say - is kept, its folder absent or not."""
    config = _library(tmp_path)
    (tmp_path / "Models" / "Dog" / "Hound").rename(tmp_path / "Hound")

    result = forget_gone_packs(config, MODELS, _ids(config, "Hound", "Wyvern", "Elf"))

    assert (result.packs, result.kept) == (0, 3)
    assert set(_marks(config)) == {"Elf", "Dragon", "Wyvern", "Hound"}


def test_a_library_that_is_not_there_is_refused(tmp_path):
    config = _library(tmp_path)
    _gone(tmp_path, config, "Dragon")
    named = _ids(config, "Dragon")
    (tmp_path / "Models").rename(tmp_path / "Models-elsewhere")
    (tmp_path / "Models").mkdir()

    with pytest.raises(GoneRefused, match="“Models” is not there"):
        forget_gone_packs(config, MODELS, named)

    assert "Dragon" in _marks(config)


def test_cut_off_part_way_and_finished_by_a_second(tmp_path, monkeypatch):
    config = _library(tmp_path)
    _gone(tmp_path, config, "Dragon", "Hound")
    named = _ids(config, "Dragon", "Hound")
    monkeypatch.setattr(gone_mod, "FIRST_BUDGET", 2)
    monkeypatch.setattr(forget_mod, "MIN_BUDGET", 2)
    monkeypatch.setattr(forget_mod, "MAX_BUDGET", 2)
    cancel = threading.Event()

    def stop_after_the_first_step(result):
        if result.steps:
            cancel.set()

    first = forget_gone_packs(config, MODELS, named, cancel=cancel, on_progress=stop_after_the_first_step)
    second = forget_gone_packs(config, MODELS, named)

    assert (first.steps, first.packs, first.left) == (1, 0, 2)
    assert "stopped after 0 of 2: 2 are still listed. Forget them again to finish." in first.summary()
    assert (second.packs, second.left) == (2, 0)
    conn = _conn(config)
    try:
        assert library_db.count_orphaned_images(conn) == 0
    finally:
        conn.close()


# --- never while a share holds a folder no pack has ---


def _attached(config, pack_id: int) -> tuple[int, int, int, int]:
    """A pack's models, their thumbnails, its tags and its favorites."""
    conn = _conn(config)
    try:
        return conn.execute(
            """
            SELECT (SELECT COUNT(*) FROM models WHERE pack_id = :p),
                (SELECT COUNT(*) FROM images.thumbnails t JOIN models m ON m.id = t.model_id WHERE m.pack_id = :p),
                (SELECT COUNT(*) FROM pack_tags WHERE pack_id = :p),
                (SELECT COUNT(*) FROM user_marks u LEFT JOIN models m ON m.id = u.model_id
                  WHERE u.kind = 'favorite' AND (u.pack_id = :p OR m.pack_id = :p))
            """,
            {"p": pack_id},
        ).fetchone()[:]
    finally:
        conn.close()


def test_a_pack_put_back_under_another_name_waits_for_the_reading_that_carries_it(tmp_path):
    """Marked gone by a reading, then put back by hand under another name
    before the next one. Still absent at its old path, so still listed -
    and forgotten then, the next reading would have adopted its folder
    bare."""
    config = _library(tmp_path)
    _gone(tmp_path, config, "Dragon")
    (dragon,) = _ids(config, "Dragon")
    attached = _attached(config, dragon)
    (tmp_path / "aside" / "Dragon").rename(tmp_path / "Models" / "Dog" / "Dragon (fixed)")

    listing = _listing(config)
    with pytest.raises(GoneRefused) as refused:
        forget_gone_packs(config, MODELS, [dragon])
    result = reconcile_library(config)

    assert [row["display_name"] for row in listing.packs] == ["Dragon"]
    assert [(library.label, folder) for library, folder in listing.unread] == [("Models", "Dog/Dragon (fixed)")]
    assert listing.wait == (
        "A folder no pack has yet is in “Models”: Dog/Dragon (fixed). It could be one of these packs, put back: "
        "import “Models” again before forgetting them."
    )
    assert str(refused.value) == listing.wait
    assert result.moved and not result.adopted
    assert _ids(config, "Dragon (fixed)") == [dragon] and _marks(config)["Dragon (fixed)"] is None
    assert _attached(config, dragon) == attached == (3, 3, 1, 1)


def test_a_category_s_list_waits_for_a_folder_in_any_category(tmp_path):
    config = _library(tmp_path)
    _gone(tmp_path, config, "Dragon", "Hound")
    (tmp_path / "aside" / "Dragon").rename(tmp_path / "Models" / "Dog" / "Dragon (fixed)")

    listing = _listing(config, "Cat")
    with pytest.raises(GoneRefused):
        forget_gone_packs(config, MODELS, _ids(config, "Hound"), category="Dog")

    assert listing.wait is not None
    assert set(_marks(config)) == {"Elf", "Dragon", "Wyvern", "Hound"}


def test_a_pack_put_back_in_another_library_waits_too(tmp_path):
    """A reading carries an exact match from one share to another, so every
    library is looked at."""
    config = _library(tmp_path)
    _gone(tmp_path, config, "Hound")
    (hound,) = _ids(config, "Hound")
    (tmp_path / "aside" / "Hound").rename(tmp_path / "stl_lib" / "Cat" / "Hound")

    wait = _listing(config).wait
    result = reconcile_library(config)

    assert wait == (
        "A folder no pack has yet is in “stl_lib”: Cat/Hound. It could be one of these packs, put back: "
        "import “stl_lib” again before forgetting them."
    )
    assert result.moved and _ids(config, "Hound") == [hound]
    assert _pack_folder(config, hound) == str(tmp_path / "stl_lib" / "Cat" / "Hound")


def _pack_folder(config, pack_id: int) -> str:
    conn = _conn(config)
    try:
        return conn.execute("SELECT stl_out_path FROM packs WHERE id = ?", (pack_id,)).fetchone()[0]
    finally:
        conn.close()


def _new_folder(path) -> None:
    path.mkdir(parents=True)
    _write_cube_stl(path / "new.stl")


def test_the_wait_names_three_folders_and_counts_the_rest(tmp_path):
    config = _library(tmp_path)
    _gone(tmp_path, config, "Dragon")
    _new_folder(tmp_path / "stl_lib" / "Cat" / "Basilisk")
    for name in ("Gryphon", "Hydra", "Manticore", "Roc"):
        _new_folder(tmp_path / "Models" / "Cat" / name)

    wait = _listing(config).wait

    assert wait == (
        "5 folders no pack has yet are on the shares: Cat/Basilisk in “stl_lib”, Cat/Gryphon in “Models”, "
        "Cat/Hydra in “Models” and 2 more. Any of them could be one of these packs, put back: "
        "import “stl_lib” again and “Models” again before forgetting them."
    )


def test_a_library_never_imported_is_named_for_its_import(tmp_path):
    config = _library(tmp_path)
    _gone(tmp_path, config, "Dragon")
    _new_folder(tmp_path / "stl_lib" / "Cat" / "Basilisk")
    _new_folder(tmp_path / "stl_lib" / "Cat" / "Gryphon")
    conn = _conn(config)
    try:
        with conn:
            conn.execute("DELETE FROM library_imports WHERE folder_id = ?", (STL_LIB,))
    finally:
        conn.close()

    assert _listing(config).wait == (
        "2 folders no pack has yet are in “stl_lib”: Cat/Basilisk, Cat/Gryphon. Any of them could be one of these "
        "packs, put back: import “stl_lib” before forgetting them."
    )


def test_a_forgotten_library_holds_nothing(tmp_path):
    """Every folder of a forgotten library has no row, on purpose, and only
    its own import reads it again: it would hold the forget for good."""
    config = _library(tmp_path)
    (tmp_path / "stl_lib" / "Cat" / "Elf").rename(tmp_path / "Elf")
    reconcile_library(config)
    forget_library(config, MODELS, user_id=None)
    conn = _conn(config)
    try:
        listing = gone_listing(conn, library_folders.folder(conn, STL_LIB))
    finally:
        conn.close()

    result = forget_gone_packs(config, STL_LIB, listing.ids)

    assert [row["display_name"] for row in listing.packs] == ["Elf"]
    assert (listing.unread, listing.wait) == ([], None)
    assert result.packs == 1


def test_nothing_is_walked_while_nothing_is_listed(tmp_path, monkeypatch):
    config = _library(tmp_path)
    _new_folder(tmp_path / "Models" / "Cat" / "Gryphon")
    walked = []
    monkeypatch.setattr(gone_mod, "walk_pack_dirs", lambda *args: walked.append(args) or ([], []))

    listing = _listing(config)

    assert (listing.packs, listing.unread, listing.wait, walked) == ([], [], None, [])


def test_a_step_over_a_list_passes_over_an_id_with_no_pack(tmp_path):
    config = _library(tmp_path)
    conn = _conn(config)
    try:
        named = [999_999, *(_pack(conn, name)["id"] for name in ("Wyvern", "Hound"))]
        step = library_db.forget_next_of(conn, named, 1_000)
        nothing = library_db.forget_next_of(conn, named, 1_000)
    finally:
        conn.close()

    assert (step.packs, step.models, step.files, sorted(step.forgotten)) == (2, 2, 2, sorted(named[1:]))
    assert nothing is None


def test_a_database_at_schema_45_gains_the_mark(tmp_path):
    config = _library(tmp_path)
    conn = _conn(config)
    try:
        conn.execute("DROP INDEX IF EXISTS idx_packs_missing")
        conn.execute("ALTER TABLE packs DROP COLUMN missing_since")
        conn.execute("PRAGMA user_version = 45")
        conn.commit()
        library_db.initialize_schema(conn)
        marks = {row["missing_since"] for row in conn.execute("SELECT * FROM packs")}
        version = conn.execute("PRAGMA user_version").fetchone()[0]
        indexes = {r[1] for r in conn.execute("PRAGMA index_list(packs)")}
    finally:
        conn.close()

    assert version == library_db._SCHEMA_VERSION >= 46
    assert marks == {None}
    assert "idx_packs_missing" in indexes


# --- the pages ---


@pytest.fixture
def client(tmp_path):
    config = _library(tmp_path)
    _gone(tmp_path, config, "Dragon", "Hound")
    conn = _conn(config)
    try:
        one = library_db.get_user_id_by_name(conn, "one")
        library_db.set_user_role(conn, one, "admin")
        library_db.set_user_password_hash(conn, one, hash_password("testpass123"))
    finally:
        conn.close()
    with TestClient(create_app(config)) as c:
        c.config = config
        c.tmp_path = tmp_path
        c.post(
            "/login",
            data={"display_name": "one", "password": "testpass123", "csrf_token": _csrf(c.get("/login").text)},
        )
        yield c


def _flat(text: str) -> str:
    return " ".join(text.split())


def _section(client, library: int) -> str:
    page = _flat(client.get(f"/admin/libraries?library={library}").text)
    return page[page.index(f'id="import-library-{library}"') :]


def _pop_up(client, query: str = "") -> str:
    r = client.get(f"/admin/libraries/{MODELS}/gone/forget{query}", headers={"HX-Request": "true"})
    assert r.status_code == 200
    return _flat(r.text)


def test_the_import_page_says_how_many_a_reading_found_gone(client):
    models = _section(client, MODELS)
    other = _section(client, STL_LIB)

    assert "<strong>2 packs</strong> are missing from the share. The tags, marks and prints of" in models
    assert f'<a href="/admin/libraries/{MODELS}/gone">See which, and forget them</a>' in models
    assert "missing from the share" not in other


def test_the_list_shows_each_pack_by_category_with_what_is_attached(client):
    page = _flat(client.get(f"/admin/libraries/{MODELS}/gone").text)

    assert "<h2>Missing from “Models”</h2>" in page
    assert "<strong>2 packs</strong> in 2 categories: 4 models" in page
    assert f'href="/admin/libraries/{MODELS}/gone/forget" data-fetch-modal' in page
    assert ">Forget all 2 packs…</a>" in page
    assert f'href="/admin/libraries/{MODELS}/gone/forget?category=Cat"' in page
    assert "<h3>Cat</h3>" in page and "<h3>Dog</h3>" in page
    assert "<code>Cat/Dragon</code>" in page
    assert "3 thumbnails · 1 favorite · 1 wishlist entry · 1 tag · a cover chosen by hand · 1 print job" in page


def test_each_categorys_packs_fold_and_are_drawn_folded(client):
    """A category of 50 packs or fewer was drawn open. Its line, with
    its count and Forget…, stays in sight."""
    page = client.get(f"/admin/libraries/{MODELS}/gone").text

    assert folding.sections(page) == {"gone-packs-1": False, "gone-packs-2": False}
    outside = folding.outside(page)
    assert "<h3>Cat</h3>" in outside and "<h3>Dog</h3>" in outside
    assert f'href="/admin/libraries/{MODELS}/gone/forget?category=Cat"' in outside
    assert "<code>Cat/Dragon</code>" not in outside


def test_the_pop_up_shows_what_goes_before_anything_does(client):
    text = _pop_up(client)

    assert "data-modal-title>Forget 2 packs missing from “Models”?<" in text
    assert "<strong>no file on the share is deleted or changed.</strong>" in text
    for line in (
        "<dt>Packs</dt> <dd>2 in 2 categories</dd>",
        "<dt>Files indexed</dt> <dd>4</dd>",
        "<dd>2 favorites of 1 account, 2 wishlist entries of 1 account</dd>",
        "<dd>2 on these packs, 1 name (the names stay for other packs)</dd>",
        "<dd>2 chosen by hand</dd>",
        "<dt>Thumbnails</dt> <dd>4</dd>",
        "<dd>2 print jobs lose their link</dd>",
        '<td>Cat</td> <td>Dragon</td> <td class="num">3</td>',
    ):
        assert line in text, line
    ids = ",".join(str(pack_id) for pack_id in _ids(client.config, "Dragon", "Hound"))
    assert f'<input type="hidden" name="ids" value="{ids}">' in text
    assert '<button type="submit" class="danger">Forget 2 packs</button>' in text
    assert set(_marks(client.config)) == {"Elf", "Dragon", "Wyvern", "Hound"}  # nothing went


def test_a_category_s_pop_up_names_only_its_packs(client):
    text = _pop_up(client, "?category=Dog")

    assert "data-modal-title>Forget 1 pack missing from Dog in “Models”?<" in text
    assert f'name="ids" value="{_ids(client.config, "Hound")[0]}"' in text
    assert '<input type="hidden" name="category" value="Dog">' in text
    assert "<td>Dragon</td>" not in text


def test_the_pop_up_names_what_holds_the_library(client):
    lock = client.app.state.library_lock
    assert lock.take(lib_lock.RENAME, MODELS) is None
    try:
        text = _pop_up(client)
        csrf = _csrf(client.get("/admin/libraries").text)
        r = client.post(
            f"/admin/libraries/{MODELS}/gone/forget",
            data={"csrf_token": csrf, "ids": ",".join(map(str, _ids(client.config, "Dragon")))},
            follow_redirects=False,
        )
    finally:
        lock.release(lib_lock.RENAME, MODELS)

    assert lib_lock.busy_message(lib_lock.RENAME) in text
    assert "Forget 2 packs</button>" not in text
    assert r.headers["location"] == f"/admin/libraries?library={MODELS}" and said_by(r) == {"busy": "library"}
    assert "Dragon" in _marks(client.config)


def test_forget_runs_in_the_import_slot_and_its_result_is_drawn_under_the_library(client):
    csrf = _csrf(client.get("/admin/libraries").text)
    ids = ",".join(map(str, _ids(client.config, "Dragon", "Hound")))

    r = client.post(
        f"/admin/libraries/{MODELS}/gone/forget", data={"csrf_token": csrf, "ids": ids}, follow_redirects=False
    )
    job = _wait(client.app.state.import_jobs)

    assert r.headers["location"] == f"/admin/libraries?library={MODELS}"
    assert job.status == "succeeded" and job.action == gone_mod.GONE_ACTION
    models = _section(client, MODELS)
    # How it ended is the progress control's.
    assert "Forgetting the packs missing from the share" not in models
    panel = " ".join(client.get("/activity/panel").text.split())
    assert "Forgot 2 packs missing from “Models”: 4 models and 4 indexed files are out of the database" in panel
    assert "A reading found" not in models  # none is left
    # Still an imported library: nothing of its own import is hidden -
    # Start thumbnails, with no backfill rendering it.
    assert "Refresh library" in models and "Start thumbnails" in models
    assert set(_marks(client.config)) == {"Elf", "Wyvern"}
    assert "Forgetting the packs missing" not in _section(client, STL_LIB)


def test_while_they_are_forgotten_the_others_wait_for_the_slot(client):
    started, release = threading.Event(), threading.Event()

    def slow(cancel):
        client.app.state.import_jobs.update_progress(
            ProgressSnapshot(log_lines=(), total=4, completed=1, so_far="2 models and 2 indexed files so far")
        )
        started.set()
        release.wait(10)
        return "done"

    client.app.state.import_jobs.start(gone_mod.GONE_ACTION, slow, payload=ForLibrary(MODELS, "Models"))
    started.wait(5)
    try:
        other = _section(client, STL_LIB)
        models = _section(client, MODELS)
        page = _flat(client.get("/admin/libraries").text)
        panel = client.get("/activity/panel").text
    finally:
        release.set()
        _wait(client.app.state.import_jobs)

    assert "Waiting: the packs missing from “Models” are being forgotten" in other
    assert "Forgetting its missing packs" in page
    # The Prepare tab's line, where a percentage followed the words.
    assert '<span class="pipeline-state">Forgetting the packs missing from the share…</span>' in models
    assert "Packs: 1/4 " in models and '<span class="items-bar-fill" style="width: 25%">' in models
    assert '<span class="pipeline-after">2 models and 2 indexed files so far</span>' in models
    assert "Stop</button>" in panel and "Forget this library…" not in other


def test_stop_on_it_pauses_no_import(client):
    tracker = client.app.state.import_tracker
    tracker.import_id = 1  # the last import's, still on the tracker

    def slow(cancel):
        cancel.wait(10)
        return "stopped"

    client.app.state.import_jobs.start(gone_mod.GONE_ACTION, slow, payload=ForLibrary(MODELS, "Models"))
    csrf = _csrf(client.get("/admin/libraries").text)
    client.post("/admin/jobs/import/cancel", data={"csrf_token": csrf})
    job = _wait(client.app.state.import_jobs)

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

    client.post(
        f"/admin/libraries/{MODELS}/gone/forget",
        data={"csrf_token": csrf, "ids": ",".join(map(str, _ids(client.config, "Dragon")))},
    )
    _wait(client.app.state.import_jobs)

    # Its own library's pass only.
    assert restarted == [MODELS]


def test_the_list_says_when_the_library_is_not_there(client):
    (client.tmp_path / "Models").rename(client.tmp_path / "Models-elsewhere")
    (client.tmp_path / "Models").mkdir()

    page = _flat(client.get(f"/admin/libraries/{MODELS}/gone").text)
    text = _pop_up(client)

    assert "“Models” is not there (" in page and "Forget all" not in page
    assert "“Models” is not there (" in text and "</button>" not in text


def test_the_list_and_its_pop_up_wait_for_a_folder_no_pack_has(client):
    (client.tmp_path / "aside" / "Dragon").rename(client.tmp_path / "Models" / "Dog" / "Dragon (fixed)")

    page = _flat(client.get(f"/admin/libraries/{MODELS}/gone").text)
    text = _pop_up(client)
    category = _pop_up(client, "?category=Dog")

    wait = "A folder no pack has yet is in “Models”: Dog/Dragon (fixed)."
    assert wait in page and "import “Models” again before forgetting them" in page
    assert "Forget all" not in page and "/gone/forget?category=" not in page
    assert wait in text and "</button>" not in text
    assert wait in category and "</button>" not in category


def test_a_rename_by_the_tool_holds_nothing(client):
    """The tool's own changes write their rows as they go: a pack renamed
    on its page is not a folder no pack has."""
    (wyvern,) = _ids(client.config, "Wyvern")
    client.post(
        f"/packs/{wyvern}/rename",
        data={"new_name": "Wyvern Rider", "csrf_token": _csrf(client.get(f"/packs/{wyvern}/rename").text)},
    )

    page = _flat(client.get(f"/admin/libraries/{MODELS}/gone").text)

    assert _pack_folder(client.config, wyvern) == str(client.tmp_path / "Models" / "Cat" / "Wyvern Rider")
    assert ">Forget all 2 packs…</a>" in page and "no pack has yet" not in page


# --- the badge, and what a viewer sees ---


def _viewer(client) -> TestClient:
    conn = _conn(client.config)
    try:
        user_id = library_db.add_user(conn, "viewer", role="viewer")
        library_db.set_user_password_hash(conn, user_id, hash_password("viewerpass123"))
    finally:
        conn.close()
    viewer = TestClient(client.app)
    viewer.post(
        "/login",
        data={"display_name": "viewer", "password": "viewerpass123", "csrf_token": _csrf(viewer.get("/login").text)},
    )
    return viewer


def _card(page: str, pack_id: int) -> str:
    start = page.index(f'data-pack="{pack_id}"')
    end = page.find('data-pack="', start + 1)
    return page[start : end if end > 0 else len(page)]


def test_a_gone_pack_is_hidden_from_viewers_everywhere(client):
    dragon, wyvern = _ids(client.config, "Dragon", "Wyvern")
    conn = _conn(client.config)
    try:
        model = conn.execute("SELECT id FROM models WHERE pack_id = ?", (dragon,)).fetchone()[0]
    finally:
        conn.close()
    viewer = _viewer(client)
    assert client.get(f"/thumbnails/{model}").status_code == 200  # there for an admin

    listed = viewer.get("/packs").text
    assert f'data-pack="{dragon}"' not in listed and f'data-pack="{wyvern}"' in listed
    assert "folder missing" not in listed
    assert f'data-pack="{dragon}"' not in viewer.get("/packs?q=Dragon").text
    for path in (
        f"/packs/{dragon}", f"/packs/{dragon}/download", f"/packs/{dragon}/cover", f"/thumbnails/{model}",
        f"/packs/{dragon}/download-selected?ids={model}",
    ):
        assert viewer.get(path, follow_redirects=False).status_code == 404, path


def test_an_admin_sees_a_gone_pack_with_its_badge_in_both_views_and_on_its_page(client):
    dragon, wyvern = _ids(client.config, "Dragon", "Wyvern")
    says = "Its folder is missing from the share, first noticed just now. Viewers do not see this pack until"

    cards = _flat(client.get("/packs").text)
    assert says in _card(cards, dragon) and "folder missing</span>" in _card(cards, dragon)
    assert "folder missing" not in _card(cards, wyvern)
    assert cards.count("folder missing</span>") == 2  # Dragon and Hound

    assert _flat(client.get("/packs?view=list").text).count("folder missing</span>") == 2
    page = _flat(client.get(f"/packs/{dragon}").text)
    assert says in page and "folder missing</span>" in page
    assert "folder missing" not in client.get(f"/packs/{wyvern}").text


def test_a_folder_put_back_brings_its_pack_back_as_an_admin_opens_it(client):
    dragon, hound = _ids(client.config, "Dragon", "Hound")
    viewer = _viewer(client)
    (client.tmp_path / "aside" / "Dragon").rename(client.tmp_path / "Models" / "Cat" / "Dragon")

    assert viewer.get(f"/packs/{dragon}").status_code == 404
    assert "folder missing" not in client.get(f"/packs/{dragon}").text

    assert viewer.get(f"/packs/{dragon}").status_code == 200
    marks = _marks(client.config)
    assert marks["Dragon"] is None and marks["Hound"] is not None


def test_a_folder_that_cannot_be_looked_at_keeps_its_badge(client, monkeypatch):
    (dragon,) = _ids(client.config, "Dragon")
    (client.tmp_path / "aside" / "Dragon").rename(client.tmp_path / "Models" / "Cat" / "Dragon")
    real = os.stat

    def refused(path, *args, **kwargs):
        if str(path).endswith("/Dragon"):
            raise PermissionError(13, "Permission denied", str(path))
        return real(path, *args, **kwargs)

    monkeypatch.setattr(gone_mod.os, "stat", refused)
    assert "folder missing</span>" in client.get(f"/packs/{dragon}").text
    assert _marks(client.config)["Dragon"] is not None


def test_a_gone_pack_is_not_looked_for_in_a_library_that_is_not_there(client, monkeypatch):
    (dragon,) = _ids(client.config, "Dragon")
    (client.tmp_path / "Models").rename(client.tmp_path / "Models-elsewhere")
    (client.tmp_path / "Models").mkdir()
    conn = _conn(client.config)
    try:
        library_folders.look_at_every_library(conn)
    finally:
        conn.close()
    monkeypatch.setattr(gone_mod, "found_again", lambda *_: pytest.fail("looked for"))

    page = client.get(f"/packs/{dragon}").text
    assert "library unavailable</span>" in page and "folder missing</span>" in page


def test_a_download_says_that_the_folder_is_gone(client):
    """Asked of the share now: Wyvern's folder goes with no reading after, so
    a viewer can still press its Download."""
    dragon, wyvern = _ids(client.config, "Dragon", "Wyvern")
    viewer = _viewer(client)
    folder = next((client.tmp_path / "Models").glob("*/Wyvern"))
    folder.rename(client.tmp_path / "aside" / "Wyvern")
    said = "This pack's folder is missing from the share, so its files cannot be downloaded."

    for who, pack_id in ((client, dragon), (viewer, wyvern)):
        answer = who.get(f"/packs/{pack_id}/download", follow_redirects=False)
        assert answer.status_code == 303 and said_by(answer)["error"] == said


def test_read_again_marks_a_pack_gone_on_its_page(client):
    (wyvern,) = _ids(client.config, "Wyvern")
    viewer = _viewer(client)
    folder = next((client.tmp_path / "Models").glob("*/Wyvern"))
    folder.rename(client.tmp_path / "aside" / "Wyvern")
    page = client.get(f"/packs/{wyvern}").text
    assert "folder missing" not in page

    client.post(f"/packs/{wyvern}/read-again", data={"csrf_token": _csrf(page)})

    assert "folder missing</span>" in client.get(f"/packs/{wyvern}").text
    assert viewer.get(f"/packs/{wyvern}").status_code == 404


def test_a_helper_is_never_sent_to_look_for_a_gone_pack(tmp_path):
    config = _library(tmp_path)
    _gone(tmp_path, config, "Dragon", "Hound")
    conn = _conn(config)
    try:
        for include_hidden in (True, False):
            folders = library_db.sample_pack_folders(conn, include_hidden=include_hidden, limit=100, folder_id=MODELS)
            assert folders and all(os.path.isdir(folder) for folder in folders)
    finally:
        conn.close()
