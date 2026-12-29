"""Names inside a library's packs that a Windows computer cannot open,
and renaming them on the share (Explorer reached one library's `Orelaia
The ?entaur Bard` only as `OGSICJ~0`, and the helper refuses such a name
before it tries)."""

from __future__ import annotations

import errno
import json
import logging
import os

import pytest
from fastapi.testclient import TestClient

from tests.unit.test_import_review import _import, _write_cube_stl
from tests.unit.test_library_walks import _config, _conn
from tests.unit.test_print_archive import _job
from omnichest3d.execution.print_archive import scan_print_archive
from omnichest3d import library_db, library_folders
from omnichest3d.execution import windows_names as windows_names_mod
from omnichest3d.execution.reconcile import reconcile_library
from omnichest3d.execution.windows_names import rename_for_windows, windows_name, windows_renames
from omnichest3d.webui.app import create_app
from omnichest3d.webui.auth import hash_password

STL_LIB = 1

#: The live cases, by shape: a folder ending in a space (579 of the 582
#: models), a `?` (2) and a `:` (1) - and two the rule must also get
#: right: a rename whose new name is taken, and one folder inside another.
LAYOUT = [
    "Carnival Baker/Carnival Baker /base.stl",
    "Grimoire/Orelaia The ?entaur Bard/bard.stl",
    "Star Wars/Body 1:6.stl",
    "Clash/a /x.stl",
    "Clash/a/y.stl",
    "Nested/b /c?/d.stl",
]


@pytest.mark.parametrize(
    "name,expected",
    [
        ("Carnival Baker ", "Carnival Baker"),
        ("Orelaia The ?entaur Bard", "Orelaia The _entaur Bard"),
        ("Body 1:6.stl", "Body 1-6.stl"),
        ("ends in dots..", "ends in dots"),
        ("a<b>|c*", "a_b__c_"),
        ("tab\there", "tab_here"),
        ("con.stl", "con_.stl"),
        ("NUL", "NUL_"),
        (" . ", "_"),
        ("Drache – groß.stl", "Drache – groß.stl"),
        ("fine name.stl", "fine name.stl"),
    ],
)
def test_a_name_is_made_one_windows_can_hold(name, expected):
    assert windows_name(name) == expected


@pytest.fixture
def library(tmp_path):
    config = _config(tmp_path, "stl_lib")
    category = tmp_path / "stl_lib" / "Cat"
    for relative in LAYOUT:
        path = category / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        _write_cube_stl(path)
    # A cover inside a renamed folder, and a model's preview with the
    # model's own `:` - the content index does not read `_img_`.
    (category / "Carnival Baker/Carnival Baker /render.jpg").write_bytes(b"\xff\xd8\xff\xe0 cover")
    (category / "Star Wars/_img_").mkdir()
    (category / "Star Wars/_img_/Body 1:6.jpg").write_bytes(b"\xff\xd8\xff\xe0 preview")
    reconcile_library(config, folder_id=None)
    _import(config, STL_LIB)
    conn = _conn(config)
    conn.row_factory = __import__("sqlite3").Row
    yield config, conn, library_folders.folder(conn, STL_LIB), category
    conn.close()


def _pack_id(conn, name):
    return conn.execute("SELECT id FROM packs WHERE display_name = ?", (name,)).fetchone()[0]


def _shown(listing):
    return {(r.pack_id, r.old) for r in listing.to_rename}


def test_the_list_names_each_folder_and_file_with_its_new_name(library):
    _config_, conn, folder, _category = library

    listing = windows_renames(conn, folder)

    rows = {(r.pack, r.old): r for r in listing.renames}
    assert set(rows) == {
        ("Carnival Baker", "Carnival Baker "),
        ("Grimoire", "Orelaia The ?entaur Bard"),
        ("Star Wars", "Body 1:6.stl"),
        ("Clash", "a "),
        ("Nested", "b "),
        ("Nested", "b /c?"),
    }
    queen = rows[("Carnival Baker", "Carnival Baker ")]
    assert (queen.new_name, queen.after, queen.is_folder, queen.models, queen.files) == (
        "Carnival Baker", "Carnival Baker", True, 1, 2
    )
    assert rows[("Star Wars", "Body 1:6.stl")].is_folder is False
    # The list shows where a folder inside another ends up once both are renamed.
    assert rows[("Nested", "b /c?")].after == "b/c_"
    # Taken by a folder already called that: kept, and says why.
    assert rows[("Clash", "a ")].kept == "“a” would have the same name there"
    assert listing.models == 4


def test_renaming_moves_every_row_with_its_file_and_keeps_each_model_s_id(library):
    config, conn, folder, category = library
    ids_before = {row[0]: row[1] for row in conn.execute("SELECT id, relative_path FROM models")}
    listing = windows_renames(conn, folder)

    result = rename_for_windows(conn, config, folder, _shown(listing), "owner")

    assert {r.old for r in result.renamed} == {
        "Carnival Baker ", "Orelaia The ?entaur Bard", "Body 1:6.stl", "b ", "b /c?"
    }
    assert result.summary() == "Renamed 4 folders and 1 file."
    on_disk = sorted(p.relative_to(category).as_posix() for p in category.rglob("*") if p.is_file())
    assert on_disk == [
        "Carnival Baker/Carnival Baker/base.stl",
        "Carnival Baker/Carnival Baker/render.jpg",
        "Clash/a /x.stl",
        "Clash/a/y.stl",
        "Grimoire/Orelaia The _entaur Bard/bard.stl",
        "Nested/b/c_/d.stl",
        "Star Wars/Body 1-6.stl",
        "Star Wars/_img_/Body 1-6.jpg",
    ]
    ids_after = {row[0]: row[1] for row in conn.execute("SELECT id, relative_path FROM models")}
    assert set(ids_after) == set(ids_before)
    assert sorted(ids_after.values()) == [
        "Body 1-6.stl", "Carnival Baker/base.stl", "Orelaia The _entaur Bard/bard.stl", "a /x.stl", "a/y.stl",
        "b/c_/d.stl",
    ]
    indexed = sorted(row[0] for row in conn.execute("SELECT relative_path FROM pack_files"))
    assert "Carnival Baker/render.jpg" in indexed and not any("?" in p or ":" in p for p in indexed)
    cover = conn.execute(
        "SELECT relative_path FROM pack_covers WHERE pack_id = ?", (_pack_id(conn, "Carnival Baker"),)
    ).fetchone()
    assert cover[0] == "Carnival Baker/render.jpg"
    # The search finds the model under its new name.
    assert conn.execute("SELECT COUNT(*) FROM models_fts WHERE models_fts MATCH '\"Body 1-6\"'").fetchone()[0] == 1
    # What is left is the one the list kept.
    assert [(r.old, bool(r.kept)) for r in windows_renames(conn, folder).renames] == [("a ", True)]


def test_a_second_copy_the_share_showed_under_an_old_name_is_deleted_or_kept(library, monkeypatch):
    """Renaming `Body 1:6.stl` can leave a second, identical `Body
    1:6.stl` beside `Body 1-6.stl`, the Unraid share's copy on another
    disk."""
    from tests.unit.test_share_copies import SecondDisk

    config, conn, folder, category = library
    disk = SecondDisk(monkeypatch)
    disk.hold(category / "Star Wars/Body 1:6.stl")
    disk.hold(category / "Grimoire/Orelaia The ?entaur Bard/bard.stl", data=b"another bard", mtime_ns=6_000_000_000)

    result = rename_for_windows(conn, config, folder, _shown(windows_renames(conn, folder)), "owner")

    left = {item.rename.old: (item.removed, item.kept) for item in result.left_behind}
    assert left == {"Body 1:6.stl": ((".",), ()), "Orelaia The ?entaur Bard": ((), ("bard.stl",))}
    assert not (category / "Star Wars/Body 1:6.stl").exists()
    assert (category / "Grimoire/Orelaia The ?entaur Bard/bard.stl").read_bytes() == b"another bard"
    assert "The share showed a second copy under 2 of the old names afterward" in result.summary()


def test_only_what_the_page_showed_is_renamed(library):
    config, conn, folder, category = library
    queen = _pack_id(conn, "Carnival Baker")

    result = rename_for_windows(conn, config, folder, {(queen, "Carnival Baker ")}, "owner")

    assert [r.old for r in result.renamed] == ["Carnival Baker "]
    assert (category / "Grimoire/Orelaia The ?entaur Bard").is_dir()


def test_a_name_taken_on_the_share_since_the_list_is_kept_and_says_so(library):
    config, conn, folder, category = library
    listing = windows_renames(conn, folder)
    (category / "Grimoire/Orelaia The _entaur Bard").mkdir()
    os.rename(category / "Star Wars/Body 1:6.stl", category / "Star Wars/moved away.stl")

    result = rename_for_windows(conn, config, folder, _shown(listing), "owner")

    kept = {r.old: r.kept for r in result.kept}
    assert kept["Orelaia The ?entaur Bard"] == "a folder called “Orelaia The _entaur Bard” is already there"
    assert kept["Body 1:6.stl"] == "the file is no longer there"
    assert (category / "Grimoire/Orelaia The ?entaur Bard/bard.stl").is_file()
    assert "2 kept as they were" in result.summary()


def test_a_rename_the_rows_refuse_is_undone_on_the_share(library, monkeypatch):
    config, conn, folder, category = library
    queen = _pack_id(conn, "Carnival Baker")

    def refuse(*_args):
        raise RuntimeError("the database said no")

    monkeypatch.setattr(windows_names_mod.library_db, "rename_in_pack", refuse)

    with pytest.raises(RuntimeError):
        rename_for_windows(conn, config, folder, {(queen, "Carnival Baker ")}, "owner")

    assert (category / "Carnival Baker/Carnival Baker /base.stl").is_file()
    assert not (category / "Carnival Baker/Carnival Baker").exists()


def _share_refuses(monkeypatch, name: str, err: int = errno.EIO) -> None:
    """The share answers a rename of `name` with `err`, as one that stops
    answering or refuses mid-list does; every other rename is made."""
    real = os.rename

    def rename(src, dst, *args, **kwargs):
        if os.path.basename(src) == name:
            raise OSError(err, os.strerror(err), str(src))
        return real(src, dst, *args, **kwargs)

    monkeypatch.setattr(windows_names_mod.os, "rename", rename)


def test_a_rename_the_share_refuses_is_kept_and_the_rest_renamed(library, monkeypatch, caplog):
    """The share's error escaped rename_for_windows, which runs in the
    request, so the page answered 500 and never said which names were
    renamed before it stopped."""
    config, conn, folder, category = library
    listing = windows_renames(conn, folder)
    _share_refuses(monkeypatch, "Orelaia The ?entaur Bard")

    with caplog.at_level(logging.WARNING, logger="omnichest3d.access"):
        result = rename_for_windows(conn, config, folder, _shown(listing), "owner")

    assert {r.old for r in result.renamed} == {"Carnival Baker ", "Body 1:6.stl", "b ", "b /c?"}
    [kept] = result.kept
    assert kept.old == "Orelaia The ?entaur Bard"
    assert kept.kept.startswith("the folder could not be renamed: input/output error (folder, mode "), kept.kept
    assert result.summary() == "Renamed 3 folders and 1 file. 1 kept as it was: see why below."
    assert (category / "Grimoire/Orelaia The ?entaur Bard/bard.stl").is_file()
    assert (category / "Star Wars/Body 1-6.stl").is_file()
    paths = {row[0] for row in conn.execute("SELECT relative_path FROM models")}
    assert "Orelaia The ?entaur Bard/bard.stl" in paths and "Body 1-6.stl" in paths
    assert any(r.getMessage().startswith("cannot rename ") and "entaur Bard" in r.getMessage() for r in caplog.records)
    # One that went meanwhile says so, in the same words as before the rename.
    _share_refuses(monkeypatch, "Orelaia The ?entaur Bard", errno.ENOENT)
    again = rename_for_windows(conn, config, folder, _shown(windows_renames(conn, folder)), "owner")
    assert [(r.old, r.kept) for r in again.kept] == [("Orelaia The ?entaur Bard", "the folder is no longer there")]


def test_a_png_preview_from_the_earlier_format_follows_its_model_too(library):
    """The readers try every suffix in PREVIEW_SUFFIXES; the rename
    moved the .jpg alone and left a .png orphaned under the old name,
    its model's preview owed again."""
    config, conn, folder, category = library
    (category / "Star Wars/_img_/Body 1:6.png").write_bytes(b"\x89PNG preview")
    listing = windows_renames(conn, folder)

    result = rename_for_windows(conn, config, folder, _shown(listing), "owner")

    assert result.kept == ()
    assert (category / "Star Wars/_img_/Body 1-6.jpg").is_file()
    assert (category / "Star Wars/_img_/Body 1-6.png").is_file()
    assert not (category / "Star Wars/_img_/Body 1:6.png").exists()


def test_a_model_renamed_onto_another_models_stem_takes_a_preview_named_by_its_name(library):
    """`Body 1:6.stl` becomes `Body 1-6.stl` beside a `Body 1-6.obj`,
    whose picture is `_img_/Body 1-6.jpg`; taking that name too would give
    the two one picture again."""
    config, conn, folder, category = library
    star_wars = _pack_id(conn, "Star Wars")
    with conn:
        conn.execute(
            "INSERT INTO models (pack_id, relative_path, ext, size_bytes) VALUES (?, 'Body 1-6.obj', 'obj', 1)",
            (star_wars,),
        )
    listing = windows_renames(conn, folder)

    result = rename_for_windows(conn, config, folder, _shown(listing), "owner")

    assert result.kept == ()
    assert (category / "Star Wars/_img_/Body 1-6.stl.jpg").read_bytes() == b"\xff\xd8\xff\xe0 preview"
    assert not (category / "Star Wars/_img_/Body 1-6.jpg").exists()
    assert conn.execute(
        "SELECT preview_by_name FROM models WHERE pack_id = ? AND relative_path = 'Body 1-6.stl'", (star_wars,)
    ).fetchone()[0] == 1


def test_a_preview_the_share_will_not_rename_is_kept_and_said(library, monkeypatch):
    config, conn, folder, category = library
    star_wars = _pack_id(conn, "Star Wars")
    _share_refuses(monkeypatch, "Body 1:6.jpg")

    result = rename_for_windows(conn, config, folder, {(star_wars, "Body 1:6.stl")}, "owner")

    assert [r.old for r in result.renamed] == ["Body 1:6.stl"]
    [kept] = result.kept
    assert (kept.pack, kept.old, kept.new_name) == ("Star Wars", "_img_/Body 1:6.jpg", "Body 1-6.jpg")
    assert kept.kept.startswith("its model was renamed, but the preview could not be renamed: input/output error")
    assert result.summary() == "Renamed 1 file. 1 kept as it was: see why below."
    assert (category / "Star Wars/Body 1-6.stl").is_file()
    assert (category / "Star Wars/_img_/Body 1:6.jpg").is_file()


def test_a_preview_rename_the_rows_refuse_is_undone_on_the_share(library, monkeypatch):
    config, conn, folder, category = library
    star_wars = _pack_id(conn, "Star Wars")
    real = windows_names_mod.library_db.rename_in_pack

    def refuse_the_preview(conn, pack_id, old, new):
        if old.endswith(".jpg"):
            raise RuntimeError("the database said no")
        return real(conn, pack_id, old, new)

    monkeypatch.setattr(windows_names_mod.library_db, "rename_in_pack", refuse_the_preview)

    with pytest.raises(RuntimeError):
        rename_for_windows(conn, config, folder, {(star_wars, "Body 1:6.stl")}, "owner")

    assert (category / "Star Wars/_img_/Body 1:6.jpg").is_file()
    assert not (category / "Star Wars/_img_/Body 1-6.jpg").exists()


def test_rename_in_pack_takes_a_name_holding_a_pattern_character_literally(library):
    """`_` and `%` are LIKE's wildcards; a folder `a_` must not move `ab/`."""
    _config_, conn, _folder, _category = library
    pack = _pack_id(conn, "Clash")
    conn.executemany(
        "INSERT INTO models (pack_id, relative_path, ext, size_bytes) VALUES (?, ?, 'stl', 1)",
        [(pack, "a_/m.stl"), (pack, "ab/m.stl")],
    )
    conn.commit()

    library_db.rename_in_pack(conn, pack, "a_", "a-")

    paths = {row[0] for row in conn.execute("SELECT relative_path FROM models WHERE pack_id = ?", (pack,))}
    assert {"a-/m.stl", "ab/m.stl"} <= paths and "a_/m.stl" not in paths


def test_a_print_under_a_renamed_folder_follows_it(library):
    """`print_archive_paths` defaults to the libraries, so a `.gcode` in a
    pack is a print job. Its row follows the move: left at the old path,
    the next scan dropped it as a job whose file is gone - with the link a
    person confirmed - and recorded the file again as a new job."""
    config, conn, folder, category = library
    _job(category / "Grimoire/Orelaia The ?entaur Bard", "bard.gcode", objects=("bard.stl",))
    scan_print_archive(config)
    job = conn.execute("SELECT id FROM print_jobs").fetchone()[0]
    model = conn.execute("SELECT id FROM models WHERE relative_path LIKE '%bard.stl'").fetchone()[0]
    conn.execute(
        "UPDATE print_job_objects SET model_id = ?, pack_id = ?, link_state = 'confirmed', confirmed_at = 'x' "
        "WHERE print_job_id = ?",
        (model, _pack_id(conn, "Grimoire"), job),
    )
    conn.commit()

    rename_for_windows(conn, config, folder, _shown(windows_renames(conn, folder)), "owner")

    moved = category / "Grimoire/Orelaia The _entaur Bard/bard.gcode"
    assert moved.is_file()
    assert conn.execute("SELECT path FROM print_jobs WHERE id = ?", (job,)).fetchone()[0] == str(moved)
    scan_print_archive(config)
    assert [tuple(row) for row in conn.execute("SELECT id, path FROM print_jobs")] == [(job, str(moved))]
    link = conn.execute("SELECT model_id, link_state FROM print_job_objects WHERE print_job_id = ?", (job,))
    assert tuple(link.fetchone()) == (model, "confirmed")


# --- the page ---


@pytest.fixture
def client(library):
    """Logged in as an admin, the library looked at: the page draws from
    the last look."""
    config, conn, _folder, _category = library
    windows_names_mod.look_for_windows_names(config, STL_LIB)
    admin = library_db.add_user(conn, "owner", "admin")
    library_db.set_user_password_hash(conn, admin, hash_password("testpass123"))
    with TestClient(create_app(config)) as c:
        page = c.get("/login").text
        csrf = page.split('name="csrf_token" value="', 1)[1].split('"', 1)[0]
        c.post("/login", data={"display_name": "owner", "password": "testpass123", "csrf_token": csrf})
        yield c


def _csrf(html):
    return html.split('name="csrf_token" value="', 1)[1].split('"', 1)[0]


def _shown_field(html):
    raw = html.split('name="shown" value="', 1)[1].split('">', 1)[0]
    return raw.replace("&#34;", '"').replace("&quot;", '"').replace("&#39;", "'").replace("&amp;", "&")


def test_the_page_lists_them_and_the_button_renames_what_it_listed(client, library):
    _config_, _conn_, _folder, category = library
    page = client.get(f"/admin/libraries/{STL_LIB}/windows-names")
    assert page.status_code == 200
    text = " ".join(page.text.split())
    assert "<p>5 names in 4 packs, with 4 models at or below them.</p>" in text
    assert "<code>Orelaia The ?entaur Bard/</code>" in text and "<code>Orelaia The _entaur Bard/</code>" in text
    assert "kept: “a” would have the same name there" in text
    assert len(json.loads(_shown_field(page.text))) == 5

    done = client.post(
        f"/admin/libraries/{STL_LIB}/windows-names",
        data={"csrf_token": _csrf(page.text), "shown": _shown_field(page.text)},
    )

    assert done.status_code == 200
    assert "Renamed 4 folders and 1 file." in done.text
    # Posted without JavaScript: Clean up this library, the step open with
    # what it did.
    assert "<h2>Clean up “stl_lib”</h2>" in done.text and 'class="cleanup-bar"' in done.text
    assert (category / "Star Wars/Body 1-6.stl").is_file()
    assert 'name="shown"' not in done.text  # only the kept one is left, and it has no button


def test_the_names_are_drawn_open_under_the_button(client, library):
    """The line counting the names and the button, then the table, open."""
    page = " ".join(client.get(f"/admin/libraries/{STL_LIB}/windows-names").text.split())

    assert "<details" not in page.split("<main", 1)[1]
    # Every name the table lists, the one kept because its new name is
    # taken among them; the line above counts the five renamed.
    assert "<h3>Names a Windows computer cannot open (6)</h3>" in page
    assert "<p>5 names in 4 packs" in page
    assert page.index(">Rename them</button>") < page.index('id="windows-names-list"')


def test_every_row_names_its_pack(client, library):
    """A pack's name was on its first row only."""
    _config_, conn, _folder, _category = library
    page = client.get(f"/admin/libraries/{STL_LIB}/windows-names").text

    rows = page.split('id="windows-names-list"', 1)[1].split("</table>", 1)[0].split("<tbody>", 1)[1].split("<tr")[1:]
    assert len(rows) == 6
    assert all('<td><a href="/packs/' in row for row in rows)
    ids = [int(row.split('<a href="/packs/', 1)[1].split('"', 1)[0]) for row in rows]
    assert len(set(ids)) < len(ids)  # a pack with more than one row names itself on each


def test_the_page_draws_from_the_last_look(client, library, monkeypatch):
    """Reading every path of the library took three seconds at a library
    of 1.2 million files on every open of the page. A look does it now, in
    the import's slot, and keeps it; the page draws from that, and a
    rename works out again only the packs it renamed in."""
    import time

    config, _conn_, _folder, _category = library
    windows_names_mod.forget(config.config_path, STL_LIB)
    first = " ".join(client.get(f"/admin/libraries/{STL_LIB}/windows-names").text.split())
    assert "Not yet checked." in first
    assert ">Check</button>" in first and 'name="shown"' not in first
    assert f'hx-post="/admin/libraries/{STL_LIB}/windows-names/look" hx-trigger="load"' in first

    looked = client.post(
        f"/admin/libraries/{STL_LIB}/windows-names/look", data={"csrf_token": _csrf(first)}, follow_redirects=False
    )

    assert looked.status_code == 303
    assert looked.headers["location"] == f"/admin/libraries/{STL_LIB}/cleanup?step=windows_names"
    runner = client.app.state.import_jobs
    deadline = time.time() + 20
    while runner.current is None or runner.current.status == "running":
        assert time.time() < deadline
        time.sleep(0.02)
    assert runner.current.status == "succeeded", runner.current.error
    import_page = " ".join(client.get(f"/admin/libraries?library={STL_LIB}").text.split())
    # The tab draws no job panel: its row says where the check stands, and the
    # step what the job did.
    assert "</strong>: done" not in import_page and "5 names in 4 packs" in import_page
    step = " ".join(client.get(f"/admin/libraries/{STL_LIB}/windows-names").text.split())
    assert "Found 5 names a Windows computer cannot open in 5 packs. 1 keeps its name: the page says why." in step
    whole = windows_names_mod.windows_renames

    def never_the_whole_library(conn, library, pack_ids=None):
        assert pack_ids is not None, "the page read every path"
        return whole(conn, library, pack_ids)

    monkeypatch.setattr(windows_names_mod, "windows_renames", never_the_whole_library)
    page = client.get(f"/admin/libraries/{STL_LIB}/windows-names").text
    assert "<p>5 names in 4 packs" in " ".join(page.split())
    done = client.post(
        f"/admin/libraries/{STL_LIB}/windows-names", data={"csrf_token": _csrf(page), "shown": _shown_field(page)}
    )
    assert "Renamed 4 folders and 1 file." in done.text and 'name="shown"' not in done.text


def test_the_page_says_what_a_second_copy_came_to(client, library, monkeypatch):
    from tests.unit.test_share_copies import SecondDisk

    _config_, _conn_, _folder, category = library
    disk = SecondDisk(monkeypatch)
    disk.hold(category / "Star Wars/Body 1:6.stl")
    page = client.get(f"/admin/libraries/{STL_LIB}/windows-names").text

    done = client.post(
        f"/admin/libraries/{STL_LIB}/windows-names", data={"csrf_token": _csrf(page), "shown": _shown_field(page)}
    )

    text = " ".join(done.text.split())
    assert "showed another copy under the old name once the first was renamed" in text
    assert "<code>Star Wars/Body 1:6.stl</code>: a second copy, the same as the renamed file, was deleted." in text


def test_the_page_says_which_rename_the_share_refused(client, library, monkeypatch):
    """An answer, not a 500."""
    _config_, _conn_, _folder, category = library
    page = client.get(f"/admin/libraries/{STL_LIB}/windows-names").text
    _share_refuses(monkeypatch, "Body 1:6.stl")

    done = client.post(
        f"/admin/libraries/{STL_LIB}/windows-names", data={"csrf_token": _csrf(page), "shown": _shown_field(page)}
    )

    assert done.status_code == 200
    text = " ".join(done.text.split())
    assert "Renamed 4 folders. 1 kept as it was: see why below." in text
    assert "<code>Star Wars/Body 1:6.stl</code>: the file could not be renamed: input/output error (file, mode " in text
    assert "Errno" not in text
    assert (category / "Star Wars/Body 1:6.stl").is_file()


def test_a_read_only_share_renames_nothing(client, library, monkeypatch):
    _config_, _conn_, _folder, category = library
    page = client.get(f"/admin/libraries/{STL_LIB}/windows-names").text
    monkeypatch.setattr(
        library_folders, "state", lambda conn, library: library_folders.FolderState(read_only=True, unavailable=False)
    )

    done = client.post(
        f"/admin/libraries/{STL_LIB}/windows-names", data={"csrf_token": _csrf(page), "shown": _shown_field(page)}
    )

    assert "“stl_lib” is read-only (the share is mounted read-only), so nothing in it can be renamed." in done.text
    assert (category / "Star Wars/Body 1:6.stl").is_file()


def test_the_library_lock_held_elsewhere_renames_nothing(client, library):
    _config_, _conn_, _folder, category = library
    page = client.get(f"/admin/libraries/{STL_LIB}/windows-names").text
    client.app.state.library_lock.take("a library import", STL_LIB)

    done = client.post(
        f"/admin/libraries/{STL_LIB}/windows-names", data={"csrf_token": _csrf(page), "shown": _shown_field(page)}
    )

    assert "The library is being walked or moved right now (a library import)" in done.text
    assert (category / "Star Wars/Body 1:6.stl").is_file()


def test_the_import_page_links_to_it(client):
    page = client.get(f"/admin/libraries?library={STL_LIB}").text

    # A row of its own on the library's tab: its name, with its (i).
    assert f'id="check-about-{STL_LIB}-windows_names"' in page


def test_a_viewer_cannot_reach_it(library):
    config, conn, _folder, _category = library
    viewer = library_db.add_user(conn, "family", "viewer")
    library_db.set_user_password_hash(conn, viewer, hash_password("testpass123"))
    with TestClient(create_app(config)) as c:
        page = c.get("/login").text
        c.post("/login", data={"display_name": "family", "password": "testpass123", "csrf_token": _csrf(page)})

        assert c.get(f"/admin/libraries/{STL_LIB}/windows-names", follow_redirects=False).status_code in (303, 403)


def html_unescape(text):
    import html

    return html.unescape(text)


def test_a_pack_folders_own_name_is_listed_and_renamed(tmp_path):
    """The list read names inside packs only, so a pack whose own folder
    Windows cannot open - a library imported with one, or a folder made
    by hand - was never listed. It is now, and goes as the pack page
    renames a pack: its row with it, every model keeping its id, after
    the names inside it."""
    config = _config(tmp_path, "stl_lib")
    category = tmp_path / "stl_lib" / "Cat"
    for relative in ("Who? Me/inner?/a.stl", "Who? Me/b.stl", "Taken?/c.stl", "Taken_/d.stl", "Fine/e.stl"):
        path = category / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        _write_cube_stl(path)
    reconcile_library(config, folder_id=None)
    _import(config, STL_LIB)
    conn = _conn(config)
    conn.row_factory = __import__("sqlite3").Row
    folder = library_folders.folder(conn, STL_LIB)
    who = _pack_id(conn, "Who? Me")
    ids = {row[0] for row in conn.execute("SELECT id FROM models WHERE pack_id = ?", (who,))}

    listing = windows_renames(conn, folder)

    own = {r.folder: r for r in listing.renames if r.is_pack}
    assert set(own) == {"Who? Me", "Taken?"}
    assert (own["Who? Me"].new_name, own["Who? Me"].models, own["Who? Me"].kept) == ("Who_ Me", 2, "")
    assert own["Taken?"].kept == "a pack called “Taken_” is already in Cat"
    assert listing.models == 2  # the inner folder's model is counted once, under the pack

    admin = library_db.add_user(conn, "owner", "admin")
    library_db.set_user_password_hash(conn, admin, hash_password("testpass123"))
    windows_names_mod.look_for_windows_names(config, STL_LIB)
    with TestClient(create_app(config)) as c:
        page = c.get("/login").text
        c.post("/login", data={"display_name": "owner", "password": "testpass123", "csrf_token": _csrf(page)})
        page = c.get(f"/admin/libraries/{STL_LIB}/windows-names").text
        flat = " ".join(page.split())
        assert "<code>Who? Me/</code> <span class=\"meta\">the pack's own folder</span>" in flat
        assert "<code>Who_ Me/</code>" in flat
        shown = html_unescape(page.split('name="shown" value="', 1)[1].split('"', 1)[0])
        done = " ".join(
            c.post(
                f"/admin/libraries/{STL_LIB}/windows-names", data={"csrf_token": _csrf(page), "shown": shown}
            ).text.split()
        )

    assert "Renamed 2 folders." in done
    assert (category / "Who_ Me/inner_/a.stl").exists() and not (category / "Who? Me").exists()
    row = library_db.get_pack(conn, who)
    assert row["stl_out_path"] == str(category / "Who_ Me") and row["display_name"] == "Who_ Me"
    assert {r[0] for r in conn.execute("SELECT id FROM models WHERE pack_id = ?", (who,))} == ids
    assert (category / "Taken?/c.stl").exists()
    assert not [r for r in windows_renames(conn, folder).renames if r.is_pack and r.folder == "Who? Me"]
    conn.close()
