"""The print folders and Browse…: the list in the Settings page's Printers
section, which wins over OMNICHEST_PRINT_ARCHIVE_PATHS; each refusal; what a
change takes off the Prints page, said first and then done; the readers that
follow the list; and the folder browser."""

import os
from pathlib import Path
from urllib.parse import quote

import pytest
from fastapi.testclient import TestClient

from tests.unit.test_library_settings import _conn, one  # noqa: F401 - a fixture
from tests.unit.test_print_archive import _job
from tests.unit.test_webui_import import _csrf, _login_as_admin
from omnichest3d import library_db, library_folders, print_folders, settings, share_address
from omnichest3d.execution.print_archive import scan_print_archive
from omnichest3d.webui import client_folders, routes_folders, routes_printers
from omnichest3d.webui import library_lock as lib_lock
from omnichest3d.webui.app import create_app

HX = {"HX-Request": "true"}


def _paths(config) -> set[str]:
    conn = _conn(config)
    try:
        return {row["path"] for row in conn.execute("SELECT path FROM print_jobs")}
    finally:
        conn.close()


@pytest.fixture
def prints(one, tmp_path):  # noqa: F811
    """A print in stl_lib's pack, read with no print folder listed, and a
    folder of prints beside the libraries, not yet read."""
    _job(one.stl_out_path / "Cat" / "Alpha", "alpha.gcode", objects=("Alpha.stl", "Spare.stl"))
    _job(tmp_path / "prints" / "2026", "vase.gcode")
    scan_print_archive(one)
    assert _paths(one) == {str(one.stl_out_path / "Cat" / "Alpha" / "alpha.gcode")}
    return tmp_path / "prints"


# --- the list ---


def test_the_list_starts_from_the_variable_until_it_is_changed_here(one, tmp_path, monkeypatch):  # noqa: F811
    import dataclasses

    folder = tmp_path / "prints"
    folder.mkdir()
    monkeypatch.setenv("OMNICHEST_PRINT_ARCHIVE_PATHS", str(folder))
    config = dataclasses.replace(one, print_archive_paths=(folder,))
    conn = _conn(config)
    try:
        assert print_folders.named(config, conn) == (folder,)
        assert settings.current(settings.PRINT_FOLDERS, config, conn).source == settings.SOURCE_ENVIRONMENT
        print_folders.change(conn, config, (), user_id=None)
        # None listed is a list of its own, not the variable again.
        assert print_folders.named(config, conn) == ()
        assert settings.apply(config, conn).print_archive_paths == ()
        assert print_folders.roots(config, conn) == (one.stl_out_path,)
    finally:
        conn.close()


def test_a_saved_list_is_one_folder_a_line_each_a_whole_path():
    parsed = settings.parse_folders("/prints/a\n\n  /prints/b/../c  \n/prints/a")
    assert parsed == (Path("/prints/a"), Path("/prints/c"))
    assert settings.folders_text((Path("/prints/a"), Path("/prints/c"))) == "/prints/a\n/prints/c"
    with pytest.raises(settings.SettingRefused, match="starts with /"):
        settings.parse_folders("prints/a")


@pytest.mark.parametrize(
    ("typed", "said"),
    [
        ("", "Type the folder's path inside the container, such as /prints."),
        ("prints", "prints is not a path inside the container: it starts with /."),
        ("/", "The whole container cannot be a print folder."),
        ("{tmp}/absent", "There is no folder at {tmp}/absent inside the container."),
        ("{tmp}/file.txt", "{tmp}/file.txt is a file, not a folder."),
    ],
)
def test_a_folder_that_cannot_be_one_is_refused_with_a_sentence(one, tmp_path, typed, said):  # noqa: F811
    (tmp_path / "file.txt").write_text("")
    conn = _conn(one)
    try:
        with pytest.raises(print_folders.PrintFolderRefused) as refused:
            print_folders.checked(conn, one, typed.format(tmp=tmp_path))
    finally:
        conn.close()
    assert str(refused.value).startswith(said.format(tmp=tmp_path))


def test_a_folder_in_no_mapping_of_the_container_is_refused(one, tmp_path, monkeypatch):  # noqa: F811
    monkeypatch.setattr(share_address, "inside_no_mapping", lambda path, mountinfo=None: True)
    (tmp_path / "prints").mkdir()
    conn = _conn(one)
    try:
        with pytest.raises(print_folders.PrintFolderRefused, match="inside the container itself"):
            print_folders.checked(conn, one, str(tmp_path / "prints"))
        # Add a library refuses it the same way.
        with pytest.raises(library_folders.LibraryRefused, match="gone at the next update"):
            library_folders.checked_path(conn, one, str(tmp_path / "prints"))
    finally:
        conn.close()


def test_a_folder_listed_or_inside_or_holding_one_is_refused(one, tmp_path):  # noqa: F811
    (tmp_path / "prints" / "2026").mkdir(parents=True)
    conn = _conn(one)
    try:
        print_folders.change(conn, one, (tmp_path / "prints",), user_id=None)
        for typed, said in (
            (tmp_path / "prints", "is already a print folder"),
            (tmp_path / "prints" / "2026", f"is inside the print folder {tmp_path / 'prints'}"),
            (tmp_path, f"holds the print folder {tmp_path / 'prints'}"),
        ):
            with pytest.raises(print_folders.PrintFolderRefused, match=said):
                print_folders.checked(conn, one, str(typed))
    finally:
        conn.close()


# --- what a change takes off the Prints page ---


def test_the_first_folder_takes_the_libraries_prints_off_the_prints_page(one, prints):  # noqa: F811
    conn = _conn(one)
    try:
        leaving = print_folders.leaving(conn, one, (prints,))
        assert [row["path"] for row in leaving] == [str(one.stl_out_path / "Cat" / "Alpha" / "alpha.gcode")]
        assert print_folders.change(conn, one, (prints,), user_id=None) == 1
    finally:
        conn.close()
    assert _paths(one) == set()
    # The scan follows the list as saved.
    scan_print_archive(one)
    assert _paths(one) == {str(prints / "2026" / "vase.gcode")}


def test_removing_the_last_folder_takes_off_the_prints_in_no_library(one, prints):  # noqa: F811
    conn = _conn(one)
    try:
        print_folders.change(conn, one, (prints,), user_id=None)
    finally:
        conn.close()
    scan_print_archive(one)
    conn = _conn(one)
    try:
        assert [row["path"] for row in print_folders.leaving(conn, one, ())] == [str(prints / "2026" / "vase.gcode")]
        assert print_folders.leaving(conn, one, (prints,)) == []
        assert print_folders.change(conn, one, (), user_id=None) == 1
    finally:
        conn.close()
    scan_print_archive(one)
    assert _paths(one) == {str(one.stl_out_path / "Cat" / "Alpha" / "alpha.gcode")}


def test_a_link_made_by_hand_is_counted_and_a_picture_goes_with_its_print(one, prints):  # noqa: F811
    conn = _conn(one)
    try:
        job_id = conn.execute("SELECT id FROM print_jobs").fetchone()["id"]
        # One of its two objects linked by a person.
        conn.execute(
            "UPDATE print_job_objects SET confirmed_at = '2026' WHERE id = "
            "(SELECT MIN(id) FROM print_job_objects WHERE print_job_id = ?)",
            (job_id,),
        )
        conn.commit()
        library_db.record_print_job_preview(conn, job_id, b"picture")
        assert [row["confirmed"] for row in print_folders.leaving(conn, one, (prints,))] == [1]
        # "None of these" is an answer, and no link.
        conn.execute("UPDATE print_job_objects SET pack_id = NULL, model_id = NULL, link_state = 'unmatched', "
                     "confirmed_at = '2026' WHERE confirmed_at IS NULL")
        conn.commit()
        assert [row["confirmed"] for row in print_folders.leaving(conn, one, (prints,))] == [1]
    finally:
        conn.close()
    with TestClient(create_app(one)) as client:
        _login_as_admin(client)
        question = " ".join(
            client.get(f"/admin/settings/print-folders/add?path={quote(str(prints))}", headers=HX).text.split()
        )
    assert "1 object linked to a model by hand loses that link." in question
    conn = _conn(one)
    try:
        print_folders.change(conn, one, (prints,), user_id=None)
        assert library_db.get_print_job_preview(conn, job_id) is None
    finally:
        conn.close()


def test_a_library_set_aside_keeps_its_prints_while_no_folder_is_listed(one, prints):  # noqa: F811
    conn = _conn(one)
    try:
        conn.execute("UPDATE library_folders SET set_aside_at = '2026-12-17T00:00:00+00:00'")
        conn.commit()
        assert print_folders.leaving(conn, one, ()) == []
    finally:
        conn.close()


# --- the readers follow the list ---


def test_the_helpers_and_the_printer_pages_read_the_list_as_saved(one, prints):  # noqa: F811
    conn = _conn(one)
    try:
        assert client_folders.print_roots(conn, one) == []
        print_folders.change(conn, one, (prints,), user_id=None)
        assert client_folders.print_roots(conn, one) == [prints]
    finally:
        conn.close()
    assert routes_printers._archive_folder(str(prints / "2026" / "vase.gcode"), (prints,)) == "2026"
    assert routes_printers._archive_folder(str(prints / "vase.gcode"), (prints,)) == ""


# --- the Settings page ---


def _settings(client) -> str:
    return client.get("/admin/settings").text


def _add(client, token, path, **more):
    return client.post(
        "/admin/settings/print-folders/add", data={"csrf_token": token, "path": str(path), **more}, headers=HX
    ).text


def test_the_printers_section_lists_the_print_folders(one):  # noqa: F811
    with TestClient(create_app(one)) as client:
        _login_as_admin(client)
        page = " ".join(_settings(client).split())

    printers = page[page.index("<h3>Printers</h3>") :]
    assert '<div class="setting" id="setting-print-folders">' in printers
    assert "No folders added." in printers
    # Where the list came from is not said.
    assert "OMNICHEST_PRINT_ARCHIVE_PATHS" not in printers
    assert '<a href="/admin/folders?purpose=print-folder" data-fetch-modal="Choose a folder">Browse…</a>' in printers


def test_a_folder_added_with_nothing_leaving_is_listed_at_once(one, tmp_path):  # noqa: F811
    (tmp_path / "prints").mkdir()
    with TestClient(create_app(one)) as client:
        _login_as_admin(client)
        row = " ".join(_add(client, _csrf(_settings(client)), tmp_path / "prints").split())
        page = " ".join(_settings(client).split())

    assert row.startswith('<div class="setting" id="setting-print-folders">')
    assert f"<code>{tmp_path / 'prints'}</code>" in row and "name-cell-error" not in row
    assert "setting-source" not in row
    assert f"/admin/settings/print-folders/remove?path={quote(str(tmp_path / 'prints'), safe='')}" in page


def test_an_add_that_takes_prints_off_the_prints_page_asks_first(one, prints):  # noqa: F811
    with TestClient(create_app(one)) as client:
        _login_as_admin(client)
        token = _csrf(_settings(client))
        row = " ".join(_add(client, token, prints).split())
        conn = _conn(one)
        try:
            assert print_folders.named(one, conn) == ()
        finally:
            conn.close()
        question = " ".join(
            client.get(f"/admin/settings/print-folders/add?path={quote(str(prints))}", headers=HX).text.split()
        )
        done = client.post(
            "/admin/settings/print-folders/add",
            data={"csrf_token": token, "path": str(prints), "confirmed": "1"},
            follow_redirects=False,
        )

    assert "Not added yet: this would take 1 print off the Prints page." in row
    assert "by hand" not in question
    assert f'value="{prints}"' in row
    assert "<strong>1 print leaves the Prints page.</strong>" in question
    assert "With a print folder listed, the print files in the libraries are no longer read." in question
    assert str(one.stl_out_path / "Cat" / "Alpha" / "alpha.gcode") in question
    assert "Nothing on the share is touched." in question
    assert '<button type="submit" class="danger">Add</button>' in question
    assert done.status_code == 303 and done.headers["location"] == "/admin/settings#setting-print-folders"
    assert _paths(one) == set()


def test_without_javascript_the_question_is_a_page(one, prints):  # noqa: F811
    with TestClient(create_app(one)) as client:
        _login_as_admin(client)
        token = _csrf(_settings(client))
        answer = client.post(
            "/admin/settings/print-folders/add", data={"csrf_token": token, "path": str(prints)}, follow_redirects=False
        )
        page = client.get(answer.headers["location"]).text

    assert answer.status_code == 303
    assert answer.headers["location"] == f"/admin/settings/print-folders/add?path={quote(str(prints), safe='')}"
    assert "<h2>Add print folder?</h2>" in page and "1 print leaves the Prints page." in " ".join(page.split())


def test_a_refused_folder_is_said_under_the_box_with_what_was_typed(one):  # noqa: F811
    with TestClient(create_app(one)) as client:
        _login_as_admin(client)
        token = _csrf(_settings(client))
        row = _add(client, token, "prints")
        page = client.post(
            "/admin/settings/print-folders/add", data={"csrf_token": token, "path": "prints"}, follow_redirects=True
        ).text

    for answer in (row, page):
        assert "prints is not a path inside the container: it starts with /." in answer
        assert 'value="prints"' in answer and 'aria-invalid="true"' in answer


def test_remove_says_first_what_leaves_and_then_takes_it(one, prints):  # noqa: F811
    with TestClient(create_app(one)) as client:
        _login_as_admin(client)
        token = _csrf(_settings(client))
        client.post(
            "/admin/settings/print-folders/add",
            data={"csrf_token": token, "path": str(prints), "confirmed": "1"},
        )
        scan_print_archive(one)
        unknown = client.get(f"/admin/settings/print-folders/remove?path={quote(str(prints / '2026'))}", headers=HX)
        question = " ".join(
            client.get(f"/admin/settings/print-folders/remove?path={quote(str(prints))}", headers=HX).text.split()
        )
        done = client.post(
            "/admin/settings/print-folders/remove",
            data={"csrf_token": token, "path": str(prints)},
            follow_redirects=False,
        )
        page = " ".join(_settings(client).split())

    assert unknown.status_code == 404
    assert "Remove <code>" in question and "from the print folders." in question
    assert "<strong>1 print leaves the Prints page.</strong>" in question
    assert "With no print folder listed, the print files in the libraries are read" in question
    assert str(prints / "2026" / "vase.gcode") in question
    assert done.status_code == 303
    assert _paths(one) == set()
    assert "No folders added." in page


@pytest.fixture
def moved(one, prints):  # noqa: F811
    """The folder of prints listed and read, a link made by hand, and then
    the folder renamed beside where it was."""
    _job(prints / "2026", "alpha again.gcode", objects=("Alpha.stl",))
    conn = _conn(one)
    print_folders.change(conn, one, (prints,), user_id=None)
    conn.close()
    scan_print_archive(one)
    conn = _conn(one)
    with conn:
        # As an answer on the print's page marks it: here "none of these".
        conn.execute("UPDATE print_job_objects SET confirmed_at = '2026', link_state = 'unmatched', model_id = NULL, "
                     "pack_id = NULL")
    conn.close()
    prints.rename(prints.with_name("gcode"))
    return prints


def _kept(config) -> list[tuple]:
    conn = _conn(config)
    try:
        return [
            tuple(row)
            for row in conn.execute(
                "SELECT print_job_id, link_state, confirmed_at FROM print_job_objects ORDER BY print_job_id, id"
            )
        ]
    finally:
        conn.close()


@pytest.mark.parametrize("headers", [HX, {}], ids=["htmx", "plain"])
def test_a_folder_that_is_not_there_gets_a_new_path_and_keeps_its_prints(one, moved, tmp_path, headers):  # noqa: F811
    number, before = print_folders.number_of(moved), _kept(one)
    assert {(state, when) for _id, state, when in before} == {("unmatched", "2026")}
    (tmp_path / "wrong" / "2026").mkdir(parents=True)
    with TestClient(create_app(one)) as client:
        _login_as_admin(client)
        page = " ".join(_settings(client).split())
        token = _csrf(page)
        assert ">not there<" in page and f"/admin/settings/print-folders/{number}/path" in page

        def use(path):
            said = client.post(
                f"/admin/settings/print-folders/{number}/path",
                data={"csrf_token": token, "path": str(path)}, headers=headers,
            ).text
            return " ".join(said.split())

        refused = use(tmp_path / "wrong")
        assert f"No print of {moved} is in {tmp_path / 'wrong'}. The path was not changed." in refused
        # Under its own box, with what was typed, and not in Add's.
        assert refused.count('class="name-cell-error"') == refused.count(f'value="{tmp_path / "wrong"}"') == 1
        assert 'id="print-folder-path" name="path" value=""' in refused

        done = use(tmp_path / "gcode")
        assert f"<code>{tmp_path / 'gcode'}</code>" in done
        assert 'class="name-cell-error"' not in done and ">not there<" not in done
        # Pressed again on a page drawn before: nothing is left to move.
        assert f"<code>{tmp_path / 'gcode'}</code>" in use(tmp_path / "gcode")
    assert _kept(one) == before
    assert _paths(one) == {str(tmp_path / "gcode" / "2026" / name) for name in ("vase.gcode", "alpha again.gcode")}
    scan_print_archive(one)
    assert _kept(one) == before


def test_a_folder_that_is_there_has_no_box_for_a_new_path(one, moved, tmp_path):  # noqa: F811
    (tmp_path / "gcode").rename(moved)
    with TestClient(create_app(one)) as client:
        _login_as_admin(client)
        assert "New path:" not in _settings(client)
        # Listed as empty, as a share that is not mounted is: not there.
        moved.rename(tmp_path / "gcode")
        moved.mkdir()
        page = _settings(client)
    assert ">not there<" in page and "New path:" in page


def test_a_change_waits_while_the_library_is_walked(one, tmp_path):  # noqa: F811
    (tmp_path / "prints").mkdir()
    with TestClient(create_app(one)) as client:
        _login_as_admin(client)
        token = _csrf(_settings(client))
        lock = client.app.state.library_lock
        assert lock.take(lib_lock.RUN) is None
        try:
            row = _add(client, token, tmp_path / "prints")
        finally:
            lock.release(lib_lock.RUN)

    assert "The library is being walked or moved right now (a run). Nothing was changed." in row
    conn = _conn(one)
    try:
        assert print_folders.named(one, conn) == ()
    finally:
        conn.close()


def test_the_list_is_never_saved_whole_by_the_settings_box(one, tmp_path):  # noqa: F811
    with TestClient(create_app(one)) as client:
        _login_as_admin(client)
        token = _csrf(_settings(client))
        answer = client.post("/admin/settings/print-folders", data={"csrf_token": token, "value": str(tmp_path)})

    assert answer.status_code == 404


def test_the_prints_page_reads_from_the_folders_listed(one, tmp_path):  # noqa: F811
    (tmp_path / "prints").mkdir()
    with TestClient(create_app(one)) as client:
        _login_as_admin(client)
        before = " ".join(client.get("/prints").text.split())
        _add(client, _csrf(_settings(client)), tmp_path / "prints")
        after = " ".join(client.get("/prints").text.split())

    assert f"Reading from <code>{one.stl_out_path}</code>, your libraries, because no print folder" in before
    assert f"Reading from <code>{tmp_path / 'prints'}</code>." in after


# --- Browse… ---


def _browse(client, at="", purpose="library", hx=True):
    query = f"purpose={purpose}" + (f"&at={quote(str(at))}" if at else "")
    return client.get(f"/admin/folders?{query}", headers=HX if hx else {})


def test_browse_lists_a_folders_folders_as_a_person_sorts_them(one, tmp_path):  # noqa: F811
    top = tmp_path / "share"
    for name in ("beta", "alpha", "Gamma", "with\rreturn"):
        (top / name).mkdir(parents=True)
    (top / "a file.stl").write_text("")
    with TestClient(create_app(one)) as client:
        _login_as_admin(client)
        answer = _browse(client, top)
        page = _browse(client, top, hx=False).text

    body = " ".join(answer.text.split())
    names = [body.index(f">{name}</button>") for name in ("alpha", "beta", "Gamma")]
    assert names == sorted(names) and "a file.stl" not in body
    assert "1 folder with a name this page cannot show is left out." in body
    assert f'<button type="submit" name="at" value="{tmp_path}" class="folder-browser-up">Up</button>' in body
    assert '<form method="get" action="/admin/folders" class="folder-browser" data-modal-form>' in body
    # The last button has the folder shown checked, as Check would.
    assert '<form method="post" action="/admin/libraries/add/check" class="confirm-actions">' in body
    assert f'<input type="hidden" name="path" value="{top}"> <button type="submit">Use this folder</button>' in body
    assert "<html" not in answer.text and "<h2>Choose a folder</h2>" in page


def test_browse_for_a_print_folder_posts_to_its_add(one, tmp_path):  # noqa: F811
    with TestClient(create_app(one)) as client:
        _login_as_admin(client)
        body = " ".join(_browse(client, tmp_path, purpose="print-folder").text.split())
        assert _browse(client, tmp_path, purpose="elsewhere").status_code == 404

    assert '<form method="post" action="/admin/settings/print-folders/add" class="confirm-actions">' in body
    assert ">Add this folder</button>" in body


def test_browse_starts_where_the_template_maps_and_falls_back_to_the_top(one, tmp_path, monkeypatch):  # noqa: F811
    (tmp_path / "libraries" / "stl_lib").mkdir(parents=True)
    library = routes_folders._PURPOSES["library"]
    monkeypatch.setitem(routes_folders._PURPOSES, "library", {**library, "start": str(tmp_path / "libraries")})
    with TestClient(create_app(one)) as client:
        _login_as_admin(client)
        mapped = " ".join(_browse(client).text.split())
        monkeypatch.setitem(routes_folders._PURPOSES, "library", {**library, "start": str(tmp_path / "absent")})
        top = " ".join(_browse(client).text.split())
        gone = " ".join(_browse(client, tmp_path / "libraries" / "gone" / "deeper").text.split())

    assert f"<code>{tmp_path / 'libraries'}</code>" in mapped and ">stl_lib</button>" in mapped
    assert '<p class="folder-browser-at"><code>/</code></p>' in top and "folder-browser-up" not in top
    assert f"<code>{tmp_path / 'libraries'}</code>" in gone
    assert f"There is no folder at {tmp_path / 'libraries' / 'gone' / 'deeper'} inside the container." in gone


def test_browse_shows_so_many_folders_and_counts_the_rest(one, tmp_path, monkeypatch):  # noqa: F811
    monkeypatch.setattr(routes_folders, "SHOWN", 2)
    for name in ("a", "b", "c"):
        (tmp_path / "many" / name).mkdir(parents=True)
    with TestClient(create_app(one)) as client:
        _login_as_admin(client)
        body = " ".join(_browse(client, tmp_path / "many").text.split())

    assert ">a</button>" in body and ">b</button>" in body and ">c</button>" not in body
    assert "And 1 more, not shown: type the path." in body


def test_browse_says_a_folder_that_cannot_be_listed(one, tmp_path, monkeypatch):  # noqa: F811
    (tmp_path / "locked").mkdir()
    real = os.scandir

    def scandir(path):
        if Path(path) == tmp_path / "locked":
            raise PermissionError(13, "Permission denied")
        return real(path)

    monkeypatch.setattr(routes_folders.os, "scandir", scandir)
    with TestClient(create_app(one)) as client:
        _login_as_admin(client)
        body = _browse(client, tmp_path / "locked").text

    assert f"{tmp_path / 'locked'} cannot be listed: Permission denied." in body


def test_browse_marks_a_folder_inside_no_mapping(one, tmp_path, monkeypatch):  # noqa: F811
    monkeypatch.setattr(share_address, "inside_no_mapping", lambda path, mountinfo=None: True)
    with TestClient(create_app(one)) as client:
        _login_as_admin(client)
        body = _browse(client, tmp_path).text

    assert "This folder is inside the container itself, not in a mapped folder." in body


def test_a_folder_browsed_to_is_added_as_one_typed(one):  # noqa: F811
    with TestClient(create_app(one)) as client:
        _login_as_admin(client)
        page = client.get("/admin/libraries/add").text
        answer = client.post(
            "/admin/libraries/add",
            data={"csrf_token": _csrf(page), "path": str(one.stl_out_path.parent / "Models")},
            follow_redirects=False,
        )

    assert 'href="/admin/folders?purpose=library" data-fetch-modal="Choose a folder">Browse…</a>' in page
    assert answer.status_code == 303 and answer.headers["location"].startswith("/admin/libraries/add/")


def test_only_an_admin_browses(one, tmp_path):  # noqa: F811
    (tmp_path / "secret").mkdir()
    with TestClient(create_app(one)) as client:
        answer = client.get(f"/admin/folders?at={quote(str(tmp_path))}", follow_redirects=False)

    assert answer.status_code in (303, 401, 403) and "secret" not in answer.text


def test_the_prints_page_does_not_name_a_library_set_aside(one, tmp_path):  # noqa: F811
    conn = _conn(one)
    try:
        library_folders.add(conn, one, str(tmp_path / "Models"), user_id=None)
        conn.execute(
            "UPDATE library_folders SET set_aside_at = '2026-12-17T00:00:00+00:00' WHERE path = ?",
            (str(tmp_path / "Models"),),
        )
        conn.commit()
    finally:
        conn.close()
    with TestClient(create_app(one)) as client:
        _login_as_admin(client)
        page = " ".join(client.get("/prints").text.split())

    assert f"Reading from <code>{one.stl_out_path}</code>, your libraries" in page
    assert str(tmp_path / "Models") not in page
