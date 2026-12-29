"""The libraries on the pages: adding one, and each refusal; a name saved;
removing with packs and without; a library from the variable cannot be
removed; the default library, its starting value and its refusals; a
set-aside or missing library's packs hidden from viewers and badged for an
admin, and their downloads answering with a sentence; re-pointing, which
rewrites every path and keeps every id; and the union with the variable."""

import dataclasses
import os
import re

import pytest
from fastapi.testclient import TestClient

from tests.unit.test_library_walks import _config, _pack
from tests.unit.test_print_archive import _job
from tests.unit.test_webui_import import _csrf, _login_as_admin
from omnichest3d import library_db, library_folders
from omnichest3d.execution.library_import import intake_refusal
from omnichest3d.execution.print_archive import scan_print_archive
from omnichest3d.execution.reconcile import reconcile_library
from omnichest3d.planning import pack_libraries
from omnichest3d.webui.app import create_app
from omnichest3d.webui.auth import hash_password
from tests.said import said_by

_STATVFS = os.statvfs


def _read_only(monkeypatch, *libraries) -> None:
    named = {str(library) for library in libraries}

    def statvfs(path):
        found = _STATVFS(path)
        if str(path) in named:
            return os.statvfs_result((*found[:8], found.f_flag | os.ST_RDONLY, found.f_namemax))
        return found

    monkeypatch.setattr(library_folders.os, "statvfs", statvfs)


def _conn(config):
    conn = library_db.connect(config.config_path)
    library_db.initialize_schema(conn)
    return conn


@pytest.fixture
def one(tmp_path):
    """stl_lib alone in the variable, with one pack; a share at Models
    beside it holding another, which the page can add."""
    config = _config(tmp_path, "stl_lib")
    for share in ("stl_dl", "stl_tmp"):
        (tmp_path / share).mkdir()
    _pack(tmp_path / "stl_lib", "Cat", "Alpha")
    _pack(tmp_path / "Models", "Fantasy", "Dragon")
    reconcile_library(config)
    return config


def _add(conn, config, path, user_id=None):
    return library_folders.add(conn, config, str(path), user_id=user_id)


def _refusal(conn, config, path) -> str:
    with pytest.raises(library_folders.LibraryRefused) as refused:
        library_folders.add(conn, config, str(path), user_id=None)
    return str(refused.value)


# --- adding ---


def test_a_library_added_on_the_page_is_walked_and_imported_like_any_other(one, tmp_path):
    conn = _conn(one)
    try:
        library = _add(conn, one, tmp_path / "Models")
        assert (library.label, library.origin, library.read_only) == ("Models", "page", False)
        reconcile_library(one)
        dragon = conn.execute("SELECT folder_id FROM packs WHERE display_name = 'Dragon'").fetchone()[0]
    finally:
        conn.close()
    assert dragon == library.id


def test_each_refusal_of_a_new_library_is_a_sentence(one, tmp_path):
    (tmp_path / "a-file").write_text("x")
    (tmp_path / "stl_lib" / "Cat" / "Alpha" / "inner").mkdir()
    conn = _conn(one)
    try:
        refusals = {
            "empty": _refusal(conn, one, ""),
            "relative": _refusal(conn, one, "Models"),
            "missing": _refusal(conn, one, tmp_path / "nowhere"),
            "file": _refusal(conn, one, tmp_path / "a-file"),
            "same": _refusal(conn, one, tmp_path / "stl_lib"),
            "inside": _refusal(conn, one, tmp_path / "stl_lib" / "Cat"),
            "holds": _refusal(conn, one, tmp_path),
            "downloads": _refusal(conn, one, tmp_path / "stl_dl"),
            "scratch": _refusal(conn, one, tmp_path / "stl_tmp"),
            "config": _refusal(conn, one, tmp_path / "config"),
        }
    finally:
        conn.close()

    assert refusals["empty"].startswith("Type the folder's path inside the container")
    assert refusals["relative"] == "Models is not a path inside the container: it starts with /."
    assert "Map the folder in the container's settings first" in refusals["missing"]
    assert refusals["file"].endswith("a-file is a file, not a folder.")
    assert refusals["same"].endswith("is already the library “stl_lib”.")
    assert "is inside the library “stl_lib”" in refusals["inside"]
    assert "holds the library “stl_lib”" in refusals["holds"]
    assert refusals["downloads"].endswith("is inside stl_dl, where downloads arrive.")
    assert refusals["scratch"].endswith("is inside stl_tmp, the scratch space.")
    assert refusals["config"].endswith("is inside the tool's own config folder.")


def test_a_folder_that_cannot_be_listed_is_refused(one, tmp_path, monkeypatch):
    real = os.scandir

    def refused(path):
        if str(path) == str(tmp_path / "Models"):
            raise PermissionError(13, "Permission denied")
        return real(path)

    monkeypatch.setattr(library_folders.os, "scandir", refused)
    conn = _conn(one)
    try:
        assert _refusal(conn, one, tmp_path / "Models").endswith("cannot be listed: Permission denied.")
    finally:
        conn.close()


def test_a_read_only_share_is_added_and_says_so(one, tmp_path, monkeypatch):
    _read_only(monkeypatch, tmp_path / "Models")
    conn = _conn(one)
    try:
        assert _add(conn, one, tmp_path / "Models").read_only is True
    finally:
        conn.close()


# --- naming ---


def test_a_new_library_is_never_given_a_name_another_has(one, tmp_path):
    (tmp_path / "elsewhere" / "STL_LIB").mkdir(parents=True)
    (tmp_path / "third" / "stl_lib").mkdir(parents=True)
    conn = _conn(one)
    try:
        assert _add(conn, one, tmp_path / "elsewhere" / "STL_LIB").label == "STL_LIB (2)"
        assert _add(conn, one, tmp_path / "third" / "stl_lib").label == "stl_lib (3)"
    finally:
        conn.close()


def test_a_name_is_saved_and_one_name_is_one_library(one, tmp_path):
    conn = _conn(one)
    try:
        models = _add(conn, one, tmp_path / "Models")
        assert library_folders.relabel(conn, models, "  The   curated one ") == "The curated one"
        assert library_folders.folder(conn, models.id).label == "The curated one"
        with pytest.raises(library_folders.LibraryRefused, match="Another library is called “stl_lib”."):
            library_folders.relabel(conn, models, "STL_LIB")
        with pytest.raises(library_folders.LibraryRefused, match="A library needs a name."):
            library_folders.relabel(conn, models, "   ")
    finally:
        conn.close()


# --- removing ---


def test_a_page_library_with_packs_is_set_aside_and_one_without_is_removed(one, tmp_path):
    (tmp_path / "Empty").mkdir()
    conn = _conn(one)
    try:
        models = _add(conn, one, tmp_path / "Models")
        empty = _add(conn, one, tmp_path / "Empty")
        reconcile_library(one)

        assert library_folders.remove(conn, one, library_folders.folder(conn, models.id)) == library_folders.SET_ASIDE
        assert library_folders.remove(conn, one, library_folders.folder(conn, empty.id)) == library_folders.REMOVED

        assert library_folders.folder(conn, models.id).set_aside_at is not None
        assert library_folders.folder(conn, empty.id) is None
        # Its packs keep their rows, and their library.
        assert conn.execute("SELECT folder_id FROM packs WHERE display_name = 'Dragon'").fetchone()[0] == models.id
    finally:
        conn.close()
    assert (tmp_path / "Models" / "Fantasy" / "Dragon").is_dir()



def test_a_library_added_after_the_last_one_was_removed_takes_none_of_its_choices(one, tmp_path):
    """A removed library's id is never given again, so a pre-check's
    Library choice made for it names nothing, and the next library added
    does not take it over."""
    (tmp_path / "Empty").mkdir()
    (tmp_path / "Other").mkdir()
    conn = _conn(one)
    try:
        empty = _add(conn, one, tmp_path / "Empty")
        pack_libraries.set_for(one.config_path, unit_id="unit-dragon", library=empty.id, source_name="Dragon.zip")
        assert library_folders.remove(conn, one, library_folders.folder(conn, empty.id)) == library_folders.REMOVED
        other = _add(conn, one, tmp_path / "Other")
        known = {library.id for library in library_folders.folders(conn) if library.set_aside_at is None}
    finally:
        conn.close()

    assert other.id != empty.id
    assert pack_libraries.load(one.config_path, known) == {}

def test_a_library_from_the_variable_cannot_be_removed_on_the_page(one):
    conn = _conn(one)
    try:
        stl_lib = library_folders.folder_at(conn, one.stl_out_path)
        with pytest.raises(library_folders.LibraryRefused, match="take its path out of the variable"):
            library_folders.remove(conn, one, stl_lib)
    finally:
        conn.close()


def test_the_default_library_is_not_removed_until_another_is_chosen(one, tmp_path):
    conn = _conn(one)
    try:
        models = _add(conn, one, tmp_path / "Models")
        library_folders.choose_default(conn, one, models.id, user_id=None)
        with pytest.raises(library_folders.LibraryRefused, match="is the default library: choose another one first"):
            library_folders.remove(conn, one, library_folders.folder(conn, models.id))
    finally:
        conn.close()


def test_a_page_library_the_variable_names_becomes_the_variables(one, tmp_path):
    conn = _conn(one)
    try:
        models = _add(conn, one, tmp_path / "Models")
        named = dataclasses.replace(one, other_library_paths=(tmp_path / "Models",))
        library_folders.sync(conn, named)
        assert library_folders.folder(conn, models.id).origin == "environment"
        # And from the page, it now cannot be removed.
        with pytest.raises(library_folders.LibraryRefused):
            library_folders.remove(conn, named, library_folders.folder(conn, models.id))
        # A page library set aside comes back when the variable names it.
        (tmp_path / "Other").mkdir()
        other = _add(conn, one, tmp_path / "Other")
        _pack(tmp_path / "Other", "Cat", "Beta")
        reconcile_library(one)
        library_folders.remove(conn, one, library_folders.folder(conn, other.id))
        both = dataclasses.replace(named, other_library_paths=(tmp_path / "Models", tmp_path / "Other"))
        library_folders.sync(conn, both)
        assert library_folders.folder(conn, other.id).set_aside_at is None
    finally:
        conn.close()


def test_adding_a_set_aside_librarys_path_brings_it_back(one, tmp_path):
    conn = _conn(one)
    try:
        models = _add(conn, one, tmp_path / "Models")
        reconcile_library(one)
        library_folders.remove(conn, one, library_folders.folder(conn, models.id))

        back = _add(conn, one, tmp_path / "Models")
    finally:
        conn.close()
    assert back.id == models.id and back.set_aside_at is None


# --- the default library ---


def test_the_default_starts_as_the_variables_first_library(one, tmp_path):
    conn = _conn(one)
    try:
        _add(conn, one, tmp_path / "Models")
        assert library_folders.default_folder(conn, one).path == one.stl_out_path
    finally:
        conn.close()


def test_the_default_can_be_any_writable_library_that_is_there(one, tmp_path, monkeypatch):
    (tmp_path / "Third").mkdir()
    conn = _conn(one)
    try:
        models = _add(conn, one, tmp_path / "Models")
        third = _add(conn, one, tmp_path / "Third")
        library_folders.choose_default(conn, one, models.id, user_id=None)
        assert library_folders.default_folder(conn, one).id == models.id

        _read_only(monkeypatch, tmp_path / "Third")
        with pytest.raises(library_folders.LibraryRefused, match=r"“Third” is read-only .* can be filed into it\.$"):
            library_folders.choose_default(conn, one, third.id, user_id=None)
        with pytest.raises(library_folders.LibraryRefused, match="There is no such library."):
            library_folders.choose_default(conn, one, 99, user_id=None)
    finally:
        conn.close()


def test_intake_waits_while_the_chosen_default_cannot_be_written(one, tmp_path, monkeypatch):
    conn = _conn(one)
    try:
        models = _add(conn, one, tmp_path / "Models")
        library_folders.choose_default(conn, one, models.id, user_id=None)
        from omnichest3d.execution.content_index import index_library

        index_library(one)
        assert intake_refusal(conn, one) is None
        _read_only(monkeypatch, tmp_path / "Models")
        assert intake_refusal(conn, one) == (
            "“Models” is read-only (the share is mounted read-only), so no new pack can be filed into it."
        )
    finally:
        conn.close()


def _default_select(page: str) -> str:
    return " ".join(re.search(r'<select id="library-default-select".*?</select>', page, re.S).group(0).split())


def test_the_page_asks_each_share_once_and_offers_what_a_new_pack_can_go_into(one, tmp_path, monkeypatch):
    """The default's line and its choices are one ask of each share. It
    asked five times for two."""
    (tmp_path / "Third").mkdir()
    conn = _conn(one)
    try:
        models = _add(conn, one, tmp_path / "Models")
        _add(conn, one, tmp_path / "Third")
        library_folders.choose_default(conn, one, models.id, user_id=None)
    finally:
        conn.close()
    _read_only(monkeypatch, tmp_path / "Models")
    asked: list[str] = []
    real = library_folders.state
    monkeypatch.setattr(
        library_folders, "state", lambda conn, library: asked.append(library.label) or real(conn, library)
    )

    with TestClient(create_app(one)) as client:
        _login_as_admin(client)
        asked.clear()
        page = client.get("/admin/settings").text

    assert sorted(asked) == ["Models", "Third", "stl_lib"]
    assert _default_select(page) == (
        '<select id="library-default-select" name="folder_id">'
        ' <option value="2" selected>Models (cannot take new packs)</option>'
        ' <option value="1">stl_lib</option> <option value="3">Third</option> </select>'
    )
    assert (
        "“Models” is read-only (the share is mounted read-only), so no new pack can be filed into it."
        " Prepare and Run wait until you choose another."
    ) in " ".join(page.split())


def test_a_default_whose_share_came_back_is_offered_once(one, tmp_path, monkeypatch):
    """The default, read before its row asked the share, was the library
    as last looked at; a share that had come back since differed from
    its own row, and the list offered it twice, as "cannot take new
    packs" and as itself, both selected."""
    conn = _conn(one)
    try:
        models = _add(conn, one, tmp_path / "Models")
        library_folders.choose_default(conn, one, models.id, user_id=None)
    finally:
        conn.close()
    _read_only(monkeypatch, tmp_path / "Models")

    with TestClient(create_app(one)) as client:  # the startup finds it read-only
        _login_as_admin(client)
        monkeypatch.setattr(library_folders.os, "statvfs", _STATVFS)  # and it is remounted
        page = client.get("/admin/settings").text

    assert _default_select(page) == (
        '<select id="library-default-select" name="folder_id">'
        ' <option value="1">stl_lib</option> <option value="2" selected>Models</option> </select>'
    )
    assert "cannot take new packs" not in page and "Prepare and Run wait" not in page


# --- a library that is not there, to a viewer and to an admin ---


def _viewer(client, config):
    conn = _conn(config)
    try:
        user_id = library_db.add_user(conn, "viewer", role="viewer")
        library_db.set_user_password_hash(conn, user_id, hash_password("viewerpass123"))
    finally:
        conn.close()
    viewer = TestClient(client.app)
    page = viewer.get("/login")
    viewer.post("/login", data={"display_name": "viewer", "password": "viewerpass123", "csrf_token": _csrf(page.text)})
    return viewer


def test_a_set_aside_librarys_packs_are_hidden_from_viewers_and_badged_for_an_admin(one, tmp_path):
    conn = _conn(one)
    try:
        models = _add(conn, one, tmp_path / "Models")
        reconcile_library(one)
        dragon = conn.execute("SELECT id FROM packs WHERE display_name = 'Dragon'").fetchone()[0]
        library_folders.remove(conn, one, library_folders.folder(conn, models.id))
    finally:
        conn.close()

    with TestClient(create_app(one)) as client:
        _login_as_admin(client)
        viewer = _viewer(client, one)
        seen = viewer.get("/packs").text
        page = viewer.get(f"/packs/{dragon}")
        admin_list = client.get("/packs").text
        admin_page = client.get(f"/packs/{dragon}").text
        download = client.get(f"/packs/{dragon}/download", follow_redirects=False)

    assert "Dragon" not in seen and "Alpha" in seen
    assert page.status_code == 404
    assert "Dragon" in admin_list and "library unavailable" in admin_list
    assert "library unavailable" in admin_page
    assert download.status_code == 303
    assert "“Models” is set aside, so its files cannot be downloaded." in said_by(download).get("error", "")


def test_a_library_that_is_not_there_hides_its_packs_until_it_is_back(one, tmp_path):
    conn = _conn(one)
    try:
        _add(conn, one, tmp_path / "Models")
        reconcile_library(one)
    finally:
        conn.close()
    (tmp_path / "Models").rename(tmp_path / "Models-elsewhere")
    (tmp_path / "Models").mkdir()

    with TestClient(create_app(one)) as client:
        _login_as_admin(client)
        viewer = _viewer(client, one)
        assert "Dragon" not in viewer.get("/packs").text
        # Mounted again: the next page asks again, and they are back.
        (tmp_path / "Models").rmdir()
        (tmp_path / "Models-elsewhere").rename(tmp_path / "Models")
        library_folders._last_asked.clear()
        assert "Dragon" in viewer.get("/packs").text


def test_the_pack_page_names_the_library_once_there_are_several(one, tmp_path):
    with TestClient(create_app(one)) as client:
        _login_as_admin(client)
        conn = _conn(one)
        alpha = conn.execute("SELECT id FROM packs WHERE display_name = 'Alpha'").fetchone()[0]
        assert "Library:" not in client.get(f"/packs/{alpha}").text
        _add(conn, one, tmp_path / "Models")
        conn.close()
        page = client.get(f"/packs/{alpha}").text
        viewer = _viewer(client, one)
        seen = viewer.get(f"/packs/{alpha}").text

    assert re.search(r"Library: <a [^>]*>stl_lib</a>", page)
    assert "Library:" not in seen


# --- re-pointing ---


def test_re_pointing_rewrites_every_path_and_keeps_every_id(one, tmp_path):
    conn = _conn(one)
    try:
        models = _add(conn, one, tmp_path / "Models")
        reconcile_library(one)
        _job(tmp_path / "Models" / "Fantasy" / "Dragon", "dragon.gcode")
        scan_print_archive(dataclasses.replace(one, print_archive_paths=(tmp_path / "Models",)))
        before = conn.execute("SELECT id, unit_id FROM packs WHERE folder_id = ?", (models.id,)).fetchall()
        job_before = conn.execute("SELECT id FROM print_jobs").fetchall()
        library_folders.remove(conn, one, library_folders.folder(conn, models.id))
        (tmp_path / "Models").rename(tmp_path / "Models-moved")

        packs, jobs = library_folders.repoint(
            conn, one, library_folders.folder(conn, models.id), str(tmp_path / "Models-moved")
        )
        after = conn.execute("SELECT id, unit_id, stl_out_path FROM packs WHERE folder_id = ?", (models.id,)).fetchall()
        job_paths = [row[0] for row in conn.execute("SELECT path FROM print_jobs")]
        moved = library_folders.folder(conn, models.id)
        job_after = conn.execute("SELECT id FROM print_jobs").fetchall()
    finally:
        conn.close()

    assert (packs, jobs) == (1, 1)
    assert [(r[0], r[1]) for r in after] == [(r[0], r[1]) for r in before]
    assert after[0][2] == str(tmp_path / "Models-moved" / "Fantasy" / "Dragon")
    assert job_paths == [str(tmp_path / "Models-moved" / "Fantasy" / "Dragon" / "dragon.gcode")]
    assert job_after == job_before
    assert moved.path == tmp_path / "Models-moved" and moved.set_aside_at is None


def test_re_pointing_takes_over_the_empty_library_the_variables_new_path_made(one, tmp_path):
    """The Docker variable changed from the share's old path to its new
    one: on startup sync sets the old library aside and makes an empty one
    at the new path. Re-pointing the old one there makes them one."""
    old = dataclasses.replace(one, other_library_paths=(tmp_path / "Models",))
    conn = _conn(old)
    try:
        library_folders.sync(conn, old)
        reconcile_library(old)
        models = library_folders.folder_at(conn, tmp_path / "Models")
        (tmp_path / "Models").rename(tmp_path / "Share")
        new = dataclasses.replace(one, other_library_paths=(tmp_path / "Share",))
        library_folders.sync(conn, new)
        empty = library_folders.folder_at(conn, tmp_path / "Share")
        assert library_folders.folder(conn, models.id).set_aside_at is not None

        library_folders.repoint(conn, new, library_folders.folder(conn, models.id), str(tmp_path / "Share"))
        moved = library_folders.folder(conn, models.id)
        gone = library_folders.folder(conn, empty.id)
        library_folders.sync(conn, new)
        still = library_folders.folder(conn, models.id)
    finally:
        conn.close()

    assert gone is None
    assert (moved.path, moved.origin) == (tmp_path / "Share", "environment")
    assert still.set_aside_at is None


def test_re_pointing_refuses_a_library_in_use_and_one_that_holds_packs(one, tmp_path):
    (tmp_path / "Other").mkdir()
    conn = _conn(one)
    try:
        models = _add(conn, one, tmp_path / "Models")
        with pytest.raises(library_folders.LibraryRefused, match="is in use: only a library set aside"):
            library_folders.repoint(conn, one, models, str(tmp_path / "Other"))
        reconcile_library(one)
        library_folders.remove(conn, one, library_folders.folder(conn, models.id))
        with pytest.raises(library_folders.LibraryRefused, match="is already the library “stl_lib”, which holds packs"):
            library_folders.repoint(conn, one, library_folders.folder(conn, models.id), str(one.stl_out_path))
    finally:
        conn.close()


# --- the page ---


def _words(page: str) -> str:
    return " ".join(page.split())


def test_settings_holds_the_default_library_and_nothing_else_of_them(one, tmp_path):
    """Admin → Settings is for the tool as a whole."""
    conn = _conn(one)
    try:
        _add(conn, one, tmp_path / "Models")
    finally:
        conn.close()
    with TestClient(create_app(one)) as client:
        _login_as_admin(client)
        page = client.get("/admin/settings").text
        chosen = client.post(
            "/admin/settings/libraries/default", data={"csrf_token": _csrf(page), "folder_id": "2"},
            headers={"HX-Request": "true"},
        ).text
        refused = client.post(
            "/admin/settings/libraries/default", data={"csrf_token": _csrf(page), "folder_id": "9"}
        ).text

    section = _words(page.split('id="settings-libraries"')[1].split("</section>")[0])
    assert "Default library:" in section
    assert "New packs go here, unless exactly one library already has the pack's category." in section
    assert section.count("<form") == 1 and str(tmp_path) not in section
    assert '<option value="2" selected>Models</option>' in chosen
    assert "There is no such library." in refused


def test_a_librarys_settings_are_on_its_tab_and_a_name_saves_itself(one, tmp_path):
    conn = _conn(one)
    try:
        _add(conn, one, tmp_path / "Models")
        reconcile_library(one)
    finally:
        conn.close()
    popped = {"HX-Request": "true"}
    with TestClient(create_app(one)) as client:
        _login_as_admin(client)
        tab = _words(client.get("/admin/libraries?library=2").text)
        whole = client.get("/admin/libraries/2/settings").text
        popup = client.get("/admin/libraries/2/settings", headers=popped).text
        token = _csrf(whole)

        def name(label, **headers):
            data = {"csrf_token": token, "label": label}
            return client.post("/admin/libraries/2/settings/name", data=data, headers=headers)

        renamed, refused, plain = name("Curated", **popped), name("stl_lib", **popped), name("stl_lib")
        variables = _words(client.get("/admin/libraries/1/settings").text)

    assert 'href="/admin/libraries/2/settings" data-fetch-modal="Library settings">Library settings…</a>' in tab
    assert "<html" in whole and "<html" not in popup and ">Set aside</button>" in popup
    # Its own line, and the tab behind the pop-up is told.
    assert renamed.text.strip().startswith('<div id="library-2-name">') and 'value="Curated"' in renamed.text
    assert renamed.headers["hx-trigger"] == "library-changed" and "hx-trigger" not in refused.headers
    for answer in (refused.text, plain.text):
        assert "Another library is called “stl_lib”." in answer and 'value="stl_lib"' in answer
    # One from the variable says how it leaves.
    assert "take it out of that variable." in variables and ">Set aside</button>" not in variables


def test_a_library_is_set_aside_from_its_settings_and_brought_back_on_its_tab(one, tmp_path):
    conn = _conn(one)
    try:
        models = _add(conn, one, tmp_path / "Models")
        reconcile_library(one)
        library_folders.choose_default(conn, one, models.id, user_id=None)
    finally:
        conn.close()
    with TestClient(create_app(one)) as client:
        _login_as_admin(client)
        token = _csrf(client.get("/admin/libraries").text)

        def press(what, **data):
            return client.post(
                f"/admin/libraries/2/settings/{what}", data={"csrf_token": token, **data},
                headers={"HX-Request": "true"} if what == "remove" else {}, follow_redirects=False,
            )

        # The default: refused in the pop-up, which stays.
        refused = press("remove")
        client.post("/admin/settings/libraries/default", data={"csrf_token": token, "folder_id": "1"})
        aside = press("remove")
        page = _words(client.get("/admin/libraries").text)
        tab = _words(client.get("/admin/libraries?library=2").text)
        settings_page = client.get("/admin/libraries/2/settings", follow_redirects=False)
        (tmp_path / "Models").rename(tmp_path / "Moved")
        wrong = press("path", path=str(tmp_path / "nowhere"))
        said = client.get(wrong.headers["location"]).text
        back = press("path", path=str(tmp_path / "Moved"))
        after = _words(client.get(back.headers["location"]).text)

    assert refused.status_code == 200 and "is the default library: choose another one first." in refused.text
    assert (aside.status_code, aside.headers["location"]) == (303, "/admin/libraries?library=2")
    # Its tab comes last, and is not the one opened.
    assert page.index("library=1") < page.index("library=2") and 'id="import-library-1"' in page
    assert "import-tab-aside" in tab and "hidden from viewers until the library is back" in tab
    assert "Library settings…" not in tab and "hx-trigger=\"every" not in tab.split('id="import-status"')[1]
    assert settings_page.headers["location"] == "/admin/libraries?library=2"
    assert "There is no folder at" in said and f'value="{tmp_path / 'nowhere'}"' in said
    assert "import-tab-aside" not in after and f"{tmp_path / 'Moved'}</code>" in after
