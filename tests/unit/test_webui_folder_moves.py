"""The pack page's Move to category...: the folder boxes, and the
pop-up's three steps - the choice, what will happen, the move.

The mover itself is tested in test_folder_moves.py; these are about what
the pages say and refuse.
"""

import html
from pathlib import Path
from urllib.parse import parse_qs, urlparse

import pytest
from fastapi.testclient import TestClient

from tests.unit.test_webui_admin_packs import (
    _config,
    _extract_csrf,
    _login_as_admin,
    _login_as_viewer,
    _seed_pack,
)
from omnichest3d import library_db
from omnichest3d.webui import library_lock as lib_lock
from omnichest3d.webui.app import create_app
from tests.said import said_by

HTMX = {"HX-Request": "true"}
FILES = ("Sword/sword.stl", "Sword/parts/hilt.stl", "Shield/shield.stl", "Blaster/blaster.stl")


@pytest.fixture
def config(tmp_path):
    return _config(tmp_path)


@pytest.fixture
def client(config):
    with TestClient(create_app(config)) as c:
        yield c


@pytest.fixture
def props(config, tmp_path):
    return _seed_pack(config, tmp_path, name="Props", category="Cosplay", files=FILES)


def _csrf(client, pack_id):
    return _extract_csrf(client.get(f"/packs/{pack_id}").text)


def _preview(client, pack_id, ids, category="Guns", new_category="", tags="keep", headers=HTMX):
    return client.post(
        f"/packs/{pack_id}/move-folders/preview",
        data={"csrf_token": _csrf(client, pack_id), "ids": ids, "category": category,
              "new_category": new_category, "tags": tags},
        headers=headers,
    )


def _apply(client, pack_id, ids, category="Guns", tags="keep"):
    return client.post(
        f"/packs/{pack_id}/move-folders",
        data={"csrf_token": _csrf(client, pack_id), "ids": ids, "category": category, "tags": tags},
        follow_redirects=False,
    )


def _pack_at(config, path):
    conn = library_db.connect(config.config_path)
    try:
        return library_db.find_pack_by_stl_out_path(conn, str(path))
    finally:
        conn.close()


# --- the boxes ---


def test_an_admin_sees_a_box_on_each_top_level_folder_and_the_bar(client, props):
    pack_id, _ = props
    _login_as_admin(client)

    page = client.get(f"/packs/{pack_id}").text

    assert page.count('class="folder-select"') == 3
    assert 'value="Sword"' in page
    assert f'data-selection="omnichest.folders.{pack_id}"' in page
    assert "Select all folders" in page
    assert "Move to category" in page
    # Named on the button: one without answers formAction with the page's
    # own address, and the pop-up fetched the pack page into itself.
    assert f'formaction="/packs/{pack_id}/move-folders"' in page


def test_a_folder_inside_a_folder_has_no_box(client, props):
    pack_id, _ = props
    _login_as_admin(client)

    inside = client.get(f"/packs/{pack_id}?folder=Sword", headers=HTMX).text

    assert "folder-select" not in inside
    assert "Move to category" not in inside


def test_the_boxes_come_back_with_the_top_level_after_a_folder_click(client, props):
    """The bar and boxes are inside what a folder click swaps."""
    pack_id, _ = props
    _login_as_admin(client)

    top = client.get(f"/packs/{pack_id}?folder=", headers=HTMX).text

    assert top.count('class="folder-select"') == 3


def test_a_viewer_sees_no_boxes_and_cannot_reach_the_steps(client, config, props):
    pack_id, _ = props
    _login_as_admin(client)
    _login_as_viewer(client, config)

    page = client.get(f"/packs/{pack_id}").text

    assert "folder-select" not in page
    assert "Move to category" not in page
    assert client.get(f"/packs/{pack_id}/move-folders?ids=Sword").status_code == 403
    for path in ("/move-folders/preview", "/move-folders"):
        assert client.post(f"/packs/{pack_id}{path}", data={"csrf_token": "x", "ids": ["Sword"]}).status_code == 403


# --- the choice ---


def test_the_form_is_a_fragment_for_the_pop_up_preselecting_the_packs_category(client, props):
    pack_id, _ = props
    _login_as_admin(client)

    fragment = client.get(f"/packs/{pack_id}/move-folders?ids=Sword&ids=Shield", headers=HTMX).text

    assert "<html" not in fragment.lower()
    assert "data-modal-title>Move 2 folders to a category<" in fragment
    assert '<option value="Cosplay" selected>' in fragment
    assert "data-modal-form" in fragment
    assert "data-modal-dismiss" in fragment
    assert "This pack has no tags." in fragment


def test_the_form_without_javascript_is_a_page(client, props):
    pack_id, _ = props
    _login_as_admin(client)

    page = client.get(f"/packs/{pack_id}/move-folders?ids=Sword").text

    assert "<html" in page.lower()
    assert 'action="/packs/%d/move-folders/preview"' % pack_id in page


def test_a_pack_with_tags_offers_to_keep_or_clear_them(client, config, props):
    pack_id, _ = props
    _login_as_admin(client)
    conn = library_db.connect(config.config_path)
    library_db.add_tag_to_packs(conn, [pack_id], "Star Wars", user_id=None)
    conn.close()

    fragment = client.get(f"/packs/{pack_id}/move-folders?ids=Sword", headers=HTMX).text

    assert "Keep this pack&rsquo;s tags: Star Wars" in fragment
    assert 'value="clear"' in fragment


def test_back_keeps_a_new_category_in_its_box_and_the_tags_choice(client, config, props):
    pack_id, _ = props
    _login_as_admin(client)
    conn = library_db.connect(config.config_path)
    library_db.add_tag_to_packs(conn, [pack_id], "Star Wars", user_id=None)
    conn.close()

    fragment = client.get(
        f"/packs/{pack_id}/move-folders?ids=Sword&category=Props+Wall&tags=clear", headers=HTMX
    ).text

    assert 'name="new_category" value="Props Wall"' in fragment
    assert 'value="clear" checked' in fragment


# --- what will happen ---


def test_the_preview_says_what_moves_what_stays_and_why(client, config, props):
    pack_id, _ = props
    _login_as_admin(client)
    (Path(config.stl_out_path) / "Guns" / "shield").mkdir(parents=True)

    fragment = _preview(client, pack_id, ["Sword", "Shield"]).text

    assert "<html" not in fragment.lower()
    assert "data-modal-title>Move 1 folder to Guns?<" in fragment
    assert "<li>Sword</li>" in fragment
    assert "a folder called “shield” is already in Guns" in fragment
    assert "Move 1 folder</button>" in fragment
    # Nothing moved yet.
    assert (Path(config.stl_out_path) / "Cosplay" / "Props" / "Sword").is_dir()


def test_the_preview_says_the_pack_is_removed_when_nothing_is_left(client, props):
    pack_id, _ = props
    _login_as_admin(client)

    fragment = _preview(client, pack_id, ["Sword", "Shield", "Blaster"], new_category="Props Wall").text

    assert "a new category" in fragment
    assert "Nothing is left in &ldquo;Props&rdquo;, so it is removed." in fragment


def _linked_to_pack(config, pack_id: int, count: int) -> None:
    """Prints a person linked to the pack as a whole, with no model."""
    conn = library_db.connect(config.config_path)
    try:
        for n in range(count):
            job = conn.execute(
                "INSERT INTO print_jobs (path, size_bytes, modified_at, read_at) VALUES (?, 1, 'then', 'then')",
                (f"/prints/plate{n}.gcode",),
            ).lastrowid
            conn.execute(
                "INSERT INTO print_job_objects (print_job_id, name, pack_id, link_state, confirmed_at) "
                "VALUES (?, 'whole', ?, 'unique', 'then')",
                (job, pack_id),
            )
        conn.commit()
    finally:
        conn.close()


def test_the_preview_says_a_print_linked_to_the_removed_pack_goes_to_the_one_pack_taking_it(client, config, tmp_path):
    """It was let go, unsaid."""
    pack_id, _ = _seed_pack(config, tmp_path, name="Solo", category="Cosplay", files=("Sword/sword.stl",))
    _linked_to_pack(config, pack_id, 1)
    _login_as_admin(client)

    fragment = _preview(client, pack_id, ["Sword"]).text

    said = "Nothing is left in &ldquo;Solo&rdquo;, so it is removed. Its 1 linked print goes to &ldquo;Sword&rdquo;."
    assert said in fragment


def test_the_preview_says_prints_linked_to_a_pack_split_in_several_lose_their_link(client, config, props):
    pack_id, _ = props
    _linked_to_pack(config, pack_id, 2)
    _login_as_admin(client)

    fragment = _preview(client, pack_id, ["Sword", "Shield", "Blaster"]).text

    assert "Its 2 linked prints lose their link, since a print can name only one pack." in fragment


def test_the_preview_says_the_moved_packs_of_a_hidden_pack_are_hidden_too(client, config, props):
    """A new pack inherits its master pack's visibility."""
    pack_id, _ = props
    _login_as_admin(client)
    assert "is hidden, so" not in _preview(client, pack_id, ["Sword", "Shield"]).text
    conn = library_db.connect(config.config_path)
    library_db.set_pack_hidden(conn, [pack_id], hidden=True)
    conn.close()

    assert "&ldquo;Props&rdquo; is hidden, so the moved packs are hidden too." in _preview(
        client, pack_id, ["Sword", "Shield"]
    ).text
    one = _preview(client, pack_id, ["Sword"]).text
    assert "&ldquo;Props&rdquo; is hidden, so the moved pack is hidden too." in one


def test_a_bad_category_name_goes_back_to_the_form_with_the_reason(client, props):
    pack_id, _ = props
    _login_as_admin(client)

    fragment = _preview(client, pack_id, ["Sword"], new_category=".hidden").text

    assert 'class="error"' in fragment
    assert "data-modal-form" in fragment


def test_a_wrong_csrf_token_changes_nothing(client, config, props):
    pack_id, folder = props
    _login_as_admin(client)

    r = client.post(
        f"/packs/{pack_id}/move-folders",
        data={"csrf_token": "wrong", "ids": ["Sword"], "category": "Guns"},
        follow_redirects=False,
    )

    assert r.status_code == 403
    assert (folder / "Sword").is_dir()


# --- the move ---


def test_the_move_lands_back_on_the_pack_saying_what_went_where(client, config, props):
    pack_id, folder = props
    _login_as_admin(client)

    r = _apply(client, pack_id, ["Sword", "Shield"])

    assert r.status_code == 303
    target = urlparse(r.headers["location"])
    said = {**parse_qs(target.query), **{key: [value] for key, value in said_by(r).items()}}
    assert target.path == f"/packs/{pack_id}"
    assert said["notice"] == ["2 folders moved to Guns."]
    assert said["folders"] == ["clear"]
    assert _pack_at(config, Path(config.stl_out_path) / "Guns" / "Sword") is not None
    assert not (folder / "Sword").exists()
    page = client.get(r.headers["location"]).text
    assert "2 folders moved to Guns." in html.unescape(page)
    assert client.app.state.library_lock.holder is None


def test_moving_every_folder_removes_the_pack_and_lands_on_the_category(client, config, props):
    pack_id, folder = props
    _login_as_admin(client)

    r = _apply(client, pack_id, ["Sword", "Shield", "Blaster"], category="Props Wall")

    assert r.status_code == 303
    assert r.headers["location"] == "/packs?q=in%3A%22Props%20Wall%22"
    assert client.get(f"/packs/{pack_id}").status_code == 404
    assert not folder.exists()


def test_a_busy_library_refuses_and_moves_nothing(client, config, props):
    pack_id, folder = props
    _login_as_admin(client)
    client.app.state.library_lock.take(lib_lock.IMPORT, 1)
    try:
        r = _apply(client, pack_id, ["Sword"])
    finally:
        client.app.state.library_lock.release(lib_lock.IMPORT, 1)

    said = {key: [value] for key, value in said_by(r).items()}
    assert said["error"] == [lib_lock.busy_message(lib_lock.IMPORT)]
    assert (folder / "Sword").is_dir()


def test_a_folder_that_could_not_move_gets_a_page_naming_it(client, config, props, monkeypatch):
    from omnichest3d.execution import library_moves

    pack_id, folder = props
    _login_as_admin(client)
    real = library_moves.move

    def refuse_shield(source, target, config_path):
        if Path(source).name == "Shield":
            raise PermissionError(13, "Permission denied", str(source))
        return real(source, target, config_path)

    monkeypatch.setattr(library_moves, "move", refuse_shield)

    r = _apply(client, pack_id, ["Sword", "Shield"])

    assert r.status_code == 200
    assert "<h3>Moved</h3>" in r.text and ">Sword</a>" in r.text
    assert "<h3>These did not move</h3>" in r.text
    assert "<strong>Shield</strong>" in r.text
    assert (folder / "Shield").is_dir()


def test_a_folder_moved_but_neither_recorded_nor_put_back_is_named_with_where_it_is(
    client, config, props, monkeypatch
):
    """Apart from the folders that did not move, whose closing line says
    they are still in the pack - this one is not."""
    import errno

    from omnichest3d.execution import library_moves

    pack_id, folder = props
    _login_as_admin(client)
    real = library_moves.move

    def refuse_rows(conn, **kwargs):
        raise library_db.PackConflictError("the rows refused")

    def refuse_back(source, target, config_path):
        if Path(source).parent.name == "Guns":
            raise OSError(errno.EIO, "Input/output error", str(source))
        return real(source, target, config_path)

    monkeypatch.setattr(library_db, "move_folder_out", refuse_rows)
    monkeypatch.setattr(library_moves, "move", refuse_back)

    r = _apply(client, pack_id, ["Sword"])

    assert r.status_code == 200
    page = html.unescape(r.text)
    assert "<h3>Moved, but not recorded</h3>" in page and "These did not move" not in page
    assert (
        "The next reading of the library makes each a pack of its own there, its models as they were. Or move "
        "it back by hand, on the share, to where it was."
    ) in " ".join(page.split())
    assert "<strong>Sword</strong>: it is at Guns/Sword and goes back to Cosplay/Props/Sword." in page
    assert "It could not be recorded: the rows refused; and could not be moved back: input/output error" in page
    assert not (folder / "Sword").exists()


# --- A copy already in the category is deleted ---


def _indexed_pack(config, name, category, files):
    """A pack whose files are real and distinct, indexed, as the copy
    proof needs."""
    from omnichest3d.execution import content_index
    from omnichest3d.execution.pack_scan import scan_pack
    from omnichest3d.execution.run_state import UnitRecord

    conn = library_db.connect(config.config_path)
    library_db.initialize_schema(conn)
    dest = Path(config.stl_out_path) / category / name
    for relative, data in files.items():
        (dest / relative).parent.mkdir(parents=True, exist_ok=True)
        (dest / relative).write_bytes(data)
    record = UnitRecord(
        unit_id=f"unit-{category}-{name}", display_name=name, kind="single_archive", sources=["/stl_dl/x.zip"],
        destination_path=str(dest), outcome="extracted", marketing_strings_db_version=1,
    )
    pack_id = library_db.record_accepted_unit(conn, "run-1", record, scan_pack(dest))
    content_index.index_pack(conn, pack_id, dest)
    conn.close()
    return pack_id, dest


@pytest.fixture
def copy_case(config):
    host_id, host_dir = _indexed_pack(
        config, "Props", "Cosplay", {"Sword/STL/sword.stl": b"solid sword", "Shield/shield.stl": b"solid shield"}
    )
    holder_id, _ = _indexed_pack(config, "sword", "Guns", {"sword/STL/sword.stl": b"solid sword", "photo.jpg": b"j"})
    return host_id, host_dir, holder_id


def test_the_preview_shows_a_copy_beside_the_pack_that_keeps_its_files(client, copy_case):
    host_id, host_dir, holder_id = copy_case
    _login_as_admin(client)

    fragment = _preview(client, host_id, ["Sword", "Shield"]).text

    assert "data-modal-title>Move 1 folder to Guns?<" in fragment
    assert "1 folder is deleted: every file in it is already in Guns." in fragment
    assert f'<a href="/packs/{holder_id}">sword</a> in Guns' in fragment
    assert "(deleted)" in fragment and "(stays)" in fragment
    assert 'class="danger"' in fragment
    assert ">Move 1, delete 1</button>" in fragment
    assert (host_dir / "Sword").is_dir()


def test_the_preview_names_each_picture_with_the_moment_it_was_drawn(client, config, copy_case):
    """The copy that goes and the pack that keeps its files were
    pictured at bare addresses, so a cover chosen again showed as it was
    for the browser's week - on a delete's pop-up."""
    from tests.unit.test_webui_pack_cover import draw_every_picture, drawn_pictures

    host_id, _, holder_id = copy_case
    conn = library_db.connect(config.config_path)
    draw_every_picture(conn, [holder_id])
    drawn = "".join(ch for ch in library_db.get_pack_cover_generated_at(conn, holder_id) if ch.isdigit())
    sword = conn.execute(
        "SELECT id FROM models WHERE pack_id = ? AND relative_path LIKE 'Sword/%'", (host_id,)
    ).fetchone()[0]
    conn.close()
    _login_as_admin(client)

    urls = drawn_pictures(_preview(client, host_id, ["Sword"]).text)

    assert sorted(urls) == sorted([f"/thumbnails/{sword}?v=202610251011120000", f"/packs/{holder_id}/cover?v={drawn}"])


def test_a_preview_of_copies_only_offers_to_delete_them(client, copy_case):
    host_id, _, _ = copy_case
    _login_as_admin(client)

    fragment = _preview(client, host_id, ["Sword"]).text

    assert "data-modal-title>Delete 1 folder already in Guns?<" in fragment
    assert ">Delete 1 folder</button>" in fragment


def test_the_move_says_what_was_deleted(client, copy_case):
    host_id, host_dir, _ = copy_case
    _login_as_admin(client)

    r = _apply(client, host_id, ["Sword"])

    said = {key: [value] for key, value in said_by(r).items()}
    assert said["notice"] == ["1 deleted, already in Guns."]
    assert not (host_dir / "Sword").exists()


def test_a_copy_that_changed_since_the_pop_up_is_named_with_why(client, copy_case):
    import os

    host_id, host_dir, _ = copy_case
    _login_as_admin(client)
    os.utime(host_dir / "Sword" / "STL" / "sword.stl", ns=(1, 1))

    r = _apply(client, host_id, ["Sword"])

    assert r.status_code == 200
    assert "<h3>Not deleted</h3>" in r.text
    assert "<strong>Sword</strong>: a file in it changed since it was indexed" in r.text
    assert (host_dir / "Sword").is_dir()


# --- A folder that stays names its files ---


def test_a_folder_that_stays_lists_ten_of_the_files_the_other_pack_lacks_and_counts_the_rest(client, config):
    files = {f"Sword/part {n:02}.stl": b"solid part %d" % n for n in range(12)}
    host_id, _ = _indexed_pack(config, "Props", "Cosplay", {**files, "Sword/notes.txt": b"mine"})
    _indexed_pack(config, "sword", "Guns", {"sword/part 00.stl": b"solid part 0"})
    loose = {path.removeprefix("Sword/"): data for path, data in files.items()}
    bundle_id, _ = _indexed_pack(config, "Bundle", "Guns", {**loose, "notes.txt": b"mine"})
    _login_as_admin(client)

    fragment = html.unescape(_preview(client, host_id, ["Sword"]).text)

    assert (
        '<li>Sword: <span class="why">a folder called “sword” is already in Guns, '
        "and 12 of this folder's 13 files are not in it, 11 of them models:</span>"
    ) in fragment
    assert "<code>part 01.stl</code>" in fragment and "<code>part 10.stl</code>" in fragment
    assert "part 11.stl" not in fragment and "notes.txt" not in fragment
    assert "and 2 more" in fragment
    assert f'Every file in it is in <a href="/packs/{bundle_id}">“Bundle”</a> in Guns.' in fragment
