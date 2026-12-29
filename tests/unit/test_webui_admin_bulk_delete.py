"""The action dock's Delete...: the ticked packs, deleted in one go.

Three rules are what this file pins. The confirmation opens in the pop-up
Delete pack uses, and reads back the totals and then one line per pack.
And a pack that will not go does not stop the rest: each is deleted
exactly as Delete pack deletes one, the batch carries on, and a page
names the ones that stayed - which are then all the selection holds. The
browser half is tests/browser/test_delete_pack.py; one pack at a time is
tests/unit/test_webui_admin_packs.py.
"""

from __future__ import annotations

import html
import logging
import re
import shutil

import pytest
from fastapi.testclient import TestClient

from omnichest3d import library_db, library_folders
from omnichest3d.constants import UNSORTED_CATEGORY_NAME
from omnichest3d.rendering.print_job_metadata import PrintedObject
from omnichest3d.webui.app import create_app
from tests.unit.test_print_jobs import _store
from tests.unit.test_webui_admin_packs import (
    DELETIONS,
    _config,
    _extract_csrf,
    _login_as_admin,
    _login_as_viewer,
    _logged,
    _models,
    _repoint,
    _seed_pack,
    _still_there,
    _stuck,
)


@pytest.fixture
def config(tmp_path):
    return _config(tmp_path)


@pytest.fixture
def client(config):
    with TestClient(create_app(config)) as c:
        yield c


def _text(page_html: str) -> str:
    return " ".join(html.unescape(re.sub(r"<[^>]+>", " ", page_html)).split())


def _confirm(client, ids, **headers):
    return client.get("/admin/packs/delete", params={"ids": ids, "back": "/packs"}, headers=headers)


def _delete(client, ids, back="/packs"):
    csrf = _extract_csrf(client.get("/packs").text)
    return client.post(
        "/admin/packs/delete", data={"csrf_token": csrf, "ids": ids, "back": back}, follow_redirects=False
    )


# --- the dock ---


def test_the_dock_offers_delete_to_an_admin_as_a_pop_up(client, config, tmp_path):
    _login_as_admin(client)
    _seed_pack(config, tmp_path)

    page = client.get("/packs").text

    assert 'formaction="/admin/packs/delete"' in page
    assert 'data-fetch-modal="Delete the selected packs?"' in page
    # In the row kept apart for what cannot be undone, beside Merge.
    oneway = page.split("dock-actions-oneway", 1)[1].split("</div>", 1)[0]
    assert "/admin/packs/merge" in oneway and "/admin/packs/delete" in oneway


def test_a_viewer_is_offered_no_delete_and_cannot_reach_it(client, config, tmp_path):
    _login_as_admin(client)
    pack_id, dest = _seed_pack(config, tmp_path)
    _login_as_viewer(client, config)

    assert "/admin/packs/delete" not in client.get("/packs").text
    assert _confirm(client, [pack_id]).status_code == 403
    assert client.post("/admin/packs/delete", data={"csrf_token": "x", "ids": [pack_id]}).status_code == 403
    assert dest.exists()


# --- the confirmation ---


def test_the_confirmation_reads_back_the_totals_and_each_pack(client, config, tmp_path):
    _login_as_admin(client)
    a, _ = _seed_pack(config, tmp_path, name="Warden Dragon", files=("a.stl", "sub/b.stl"))
    b, _ = _seed_pack(config, tmp_path, name="bearing holder", files=("c.stl",))
    c, _ = _seed_pack(config, tmp_path, name="Castle Wall", category="Fantasy", files=("d.stl", "e.stl", "f.stl"))
    conn = library_db.connect(config.config_path)
    owner = library_db.get_user_id_by_name(conn, "owner")
    kid = library_db.add_user(conn, "kid", role="viewer")
    library_db.add_mark(conn, owner, "favorite", pack_id=a)
    library_db.add_mark(conn, owner, "favorite", model_id=library_db.list_models(conn, b)[0]["id"])  # same person
    library_db.add_mark(conn, kid, "wishlist", pack_id=c)
    conn.close()

    page = _confirm(client, [a, b, c]).text
    text = _text(page)

    assert "Delete 3 packs?" in text
    assert "This permanently deletes their folders on disk and removes them from the library." in text
    assert "Packs 3 Models 6 (6 B)" in text
    assert "Marks Favorited by 1 person, wishlisted by 1 person" in text
    assert "Prints none" in text
    # One line per pack, by name whatever the case: the order they were
    # ticked in is not one anybody can see.
    assert re.search(
        rf"bearing holder {UNSORTED_CATEGORY_NAME} 1 1 B Castle Wall Fantasy 3 3 B "
        rf"Warden Dragon {UNSORTED_CATEGORY_NAME} 2 2 B",
        text,
    )
    form = page.split('action="/admin/packs/delete"', 1)[1]
    assert {int(i) for i in re.findall(r'name="ids" value="(\d+)"', form)} == {a, b, c}
    assert 'name="csrf_token"' in form
    assert "Delete 3 packs</button>" in form


def test_delete_s_confirmation_reads_the_libraries_once(client, config, tmp_path, monkeypatch):
    """Each pack's folder, named by its library once there are several,
    from one read of the libraries. It was two statements per pack, 402 of
    the 817 a 200-pack selection ran on the copied live database."""
    _login_as_admin(client)
    ids = [_seed_pack(config, tmp_path, name=f"pack {n}")[0] for n in range(4)]
    (tmp_path / "second").mkdir()
    conn = library_db.connect(config.config_path)
    library_folders.add(conn, config, str(tmp_path / "second"), user_id=None)
    conn.close()
    statements = []
    real_connect = library_db.connect

    def traced(config_path):
        conn = real_connect(config_path)
        conn.set_trace_callback(statements.append)
        return conn

    monkeypatch.setattr(library_db, "connect", traced)

    def asked_for_libraries(pack_ids):
        statements.clear()
        page = _confirm(client, pack_ids, **{"HX-Request": "true"}).text
        return page, sum("library_folders" in statement for statement in statements)

    asked_for_libraries(ids[:1])  # whatever a first request does once
    _, for_one = asked_for_libraries(ids[:1])
    page, for_four = asked_for_libraries(ids)

    assert for_four == for_one
    for n in range(4):
        assert f'title="stl_out: {UNSORTED_CATEGORY_NAME}/pack {n}"' in page


def test_a_print_job_with_plates_from_two_of_the_packs_is_one_job(client, config, tmp_path):
    _login_as_admin(client)
    a, _ = _seed_pack(config, tmp_path, name="left", files=("a.stl",))
    b, _ = _seed_pack(config, tmp_path, name="right", files=("b.stl",))
    conn = library_db.connect(config.config_path)
    job = _store(conn, objects=(PrintedObject("a.stl", 1), PrintedObject("b.stl", 1)))
    first, second = library_db.list_print_job_objects(conn, job)
    for plate, pack in ((first, a), (second, b)):
        model = library_db.list_models(conn, pack)[0]["id"]
        library_db.set_print_job_object_link(conn, plate["id"], model_id=model, pack_id=pack, link_state="unique")
    conn.close()

    assert "Prints 1 print job loses its link" in _text(_confirm(client, [a, b]).text)


def test_a_folder_already_gone_is_counted_and_marked(client, config, tmp_path):
    _login_as_admin(client)
    a, _ = _seed_pack(config, tmp_path, name="here")
    b, gone = _seed_pack(config, tmp_path, name="gone")
    shutil.rmtree(gone)

    text = _text(_confirm(client, [a, b]).text)

    assert "Packs 2 (1 folder is already missing)" in text
    assert "gone (folder already missing)" in text
    assert "This permanently deletes their folders on disk" in text

    shutil.rmtree(tmp_path / "stl_out" / UNSORTED_CATEGORY_NAME / "here")
    text = _text(_confirm(client, [a, b]).text)
    assert "Their folders are already missing from disk, so this only removes them from the library." in text


def test_the_confirmation_says_when_the_selection_has_gone_stale(client, config, tmp_path):
    _login_as_admin(client)
    a, _ = _seed_pack(config, tmp_path)

    text = _text(_confirm(client, [a, 999999]).text)

    assert "1 of the pack you selected is no longer in the library" in text
    assert "Delete 1 pack?" in text


def test_with_nothing_left_to_delete_there_is_no_form(client, config, tmp_path):
    _login_as_admin(client)
    _seed_pack(config, tmp_path)

    page = _confirm(client, [999999]).text

    assert "Select one or more packs" in _text(page)
    assert 'action="/admin/packs/delete"' not in page


def test_the_pop_up_is_answered_with_the_fragment_alone(client, config, tmp_path):
    _login_as_admin(client)
    a, _ = _seed_pack(config, tmp_path, name="one")
    b, _ = _seed_pack(config, tmp_path, name="two")

    fragment = _confirm(client, [a, b], **{"HX-Request": "true"}).text

    assert "<html" not in fragment.lower()
    assert re.search(r"<span hidden data-modal-title>Delete 2 packs\?</span>", fragment)
    assert 'class="delete-summary"' in fragment
    assert 'action="/admin/packs/delete"' in fragment
    assert "data-modal-dismiss" in fragment  # Cancel closes the pop-up


def test_the_confirmation_keeps_the_list_it_came_from_and_nothing_off_the_site(client, config, tmp_path):
    _login_as_admin(client)
    a, _ = _seed_pack(config, tmp_path)

    kept = client.get("/admin/packs/delete", params={"ids": [a], "back": "/packs?q=dragon"}).text
    refused = client.get("/admin/packs/delete", params={"ids": [a], "back": "//evil.example"}).text

    assert 'name="back" value="/packs?q=dragon"' in kept
    assert 'name="back" value="/packs"' in refused


# --- deleting ---


def test_deleting_a_selection_removes_every_pack_and_spends_it(client, config, tmp_path, caplog):
    _login_as_admin(client)
    a, dest_a = _seed_pack(config, tmp_path, name="one", files=("a.stl", "b.stl"))
    b, dest_b = _seed_pack(config, tmp_path, name="two")

    with caplog.at_level(logging.INFO, logger=DELETIONS):
        resp = _delete(client, [a, b], back="/packs?q=o")

    assert resp.status_code == 303
    assert resp.headers["location"] == "/packs?q=o&selection=clear"
    assert not dest_a.exists() and not dest_b.exists()
    assert not _still_there(config, a) and not _still_there(config, b)
    assert client.app.state.library_lock.holder is None
    # A line before each, its files each, and one after, as Delete pack
    # writes them.
    assert _logged(caplog) == [
        ("INFO", f"owner is deleting the pack “one” (pack {a}, {dest_a}): 2 models"),
        ("INFO", "owner is deleting a.stl from one"),
        ("INFO", "owner is deleting b.stl from one"),
        ("INFO", f"owner deleted the pack “one” (pack {a}, {dest_a}): 2 models"),
        ("INFO", f"owner is deleting the pack “two” (pack {b}, {dest_b}): 1 model"),
        ("INFO", "owner is deleting model.stl from two"),
        ("INFO", f"owner deleted the pack “two” (pack {b}, {dest_b}): 1 model"),
    ]


def test_a_pack_that_went_since_the_confirmation_is_no_failure(client, config, tmp_path):
    _login_as_admin(client)
    a, dest = _seed_pack(config, tmp_path)

    resp = _delete(client, [a, 999999])

    assert resp.headers["location"] == "/packs?selection=clear"
    assert not dest.exists()


def test_one_pack_that_will_not_go_does_not_stop_the_rest(client, config, tmp_path, monkeypatch, caplog):
    _login_as_admin(client)
    a, stuck_dest = _seed_pack(config, tmp_path, name="a stuck", files=("a.stl", "sub/stuck.stl"))
    b, outside = _seed_pack(config, tmp_path, name="b outside")
    c, dest_c = _seed_pack(config, tmp_path, name="c fine")
    d, dest_d = _seed_pack(config, tmp_path, name="d fine")
    _repoint(config, b, tmp_path / "stl_out")  # the library root: refused before anything is touched
    _stuck(monkeypatch, "stuck.stl")

    with caplog.at_level(logging.INFO, logger=DELETIONS):
        resp = _delete(client, [a, b, c, d])

    assert resp.status_code == 200
    text = _text(resp.text)
    assert "Deleted 2 of 4 packs" in text
    # The page has `</a>: why`; _text turns the closing tag into the space before the colon.
    assert "a stuck : “a stuck” was only partly deleted. sub/stuck.stl could not be removed:" in text
    assert "b outside : refusing to delete" in text
    # The two that went, and only they, leave the selection.
    [stale] = re.findall(r'data-selection-stale="([^"]*)"', resp.text)
    assert sorted(int(i) for i in stale.split()) == sorted([c, d])
    assert 'data-selection="omnichest.selection"' in resp.text

    assert not dest_c.exists() and not dest_d.exists()
    assert _still_there(config, a) and _models(config, a) == ["sub/stuck.stl"]
    assert _still_there(config, b) and outside.exists()
    assert client.app.state.library_lock.holder is None
    # Three removals started, each with a line first and one a file; the
    # refused one never started.
    levels = [level for level, _ in _logged(caplog)]
    assert sorted(levels) == ["INFO"] * 9 + ["WARNING"] * 2


def test_a_busy_library_deletes_nothing(client, config, tmp_path, caplog):
    _login_as_admin(client)
    a, dest_a = _seed_pack(config, tmp_path, name="one")
    b, dest_b = _seed_pack(config, tmp_path, name="two")
    client.app.state.library_lock.take("reconcile")

    with caplog.at_level(logging.INFO, logger=DELETIONS):
        resp = _delete(client, [a, b])

    assert resp.status_code == 200
    text = _text(resp.text)
    assert "Nothing was deleted" in text
    assert "(reconcile)" in text
    assert 'data-selection-stale="' not in resp.text  # the selection is unchanged
    assert dest_a.exists() and dest_b.exists()
    assert client.app.state.library_lock.holder == "reconcile"  # not ours to give back
    assert _logged(caplog) == [("WARNING", "owner could not delete 2 packs: the library was busy (reconcile)")]


def test_a_forged_delete_is_refused(client, config, tmp_path):
    _login_as_admin(client)
    a, dest = _seed_pack(config, tmp_path)

    resp = client.post("/admin/packs/delete", data={"csrf_token": "forged", "ids": [a]}, follow_redirects=False)

    assert resp.status_code == 403
    assert dest.exists()


def test_the_return_address_stays_on_the_site(client, config, tmp_path):
    _login_as_admin(client)
    a, _ = _seed_pack(config, tmp_path)

    resp = _delete(client, [a], back="//evil.example")

    assert resp.headers["location"] == "/packs?selection=clear"


# --- the totals ---


def test_the_totals_count_each_person_once_across_the_packs(config, tmp_path):
    a, _ = _seed_pack(config, tmp_path, name="one", files=("a.stl",))
    b, _ = _seed_pack(config, tmp_path, name="two", files=("b.stl", "c.stl"))
    conn = library_db.connect(config.config_path)
    first = library_db.add_user(conn, "first", role="viewer")
    second = library_db.add_user(conn, "second", role="viewer")
    library_db.add_mark(conn, first, "favorite", pack_id=a)
    library_db.add_mark(conn, first, "favorite", pack_id=b)
    library_db.add_mark(conn, second, "favorite", model_id=library_db.list_models(conn, b)[0]["id"])

    both = library_db.pack_deletion_summary(conn, [a, b])
    one = library_db.pack_deletion_summary(conn, [a])
    rows = library_db.selected_pack_rows(conn, [b, a, 999999])
    conn.close()

    assert (both["pack_count"], both["model_count"], both["favorited_by"]) == (2, 3, 2)
    assert (one["pack_count"], one["model_count"], one["favorited_by"]) == (1, 1, 1)
    assert [(row["display_name"], row["model_count"]) for row in rows] == [("one", 1), ("two", 2)]


def test_the_totals_name_every_tag_once_and_what_is_set_on_the_models(client, config, tmp_path):
    """As Delete pack names one pack's."""
    _login_as_admin(client)
    a, _ = _seed_pack(config, tmp_path, name="one", files=("a.stl",))
    b, _ = _seed_pack(config, tmp_path, name="two", files=("b.stl", "c.stl"))
    conn = library_db.connect(config.config_path)
    owner = library_db.get_user_id_by_name(conn, "owner")
    library_db.add_tag_to_packs(conn, [a, b], "terrain", user_id=owner)
    library_db.add_tag_to_packs(conn, [b], "Bases", user_id=owner)
    with conn:
        conn.execute("UPDATE models SET printed_status = 'successful' WHERE pack_id = ?", (b,))
    conn.close()

    text = _text(_confirm(client, [a, b]).text)

    assert "Tags Bases, terrain Marks none Set on their models A printed status on 2 Prints none" in text


def test_the_totals_of_untagged_packs_say_none(client, config, tmp_path):
    _login_as_admin(client)
    a, _ = _seed_pack(config, tmp_path)

    text = _text(_confirm(client, [a]).text)

    assert "Tags none" in text and "Set on their models none" in text
