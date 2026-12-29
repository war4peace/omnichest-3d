"""The pack page's Delete... and Delete this folder...: who sees them,
what their pop-ups show, what they refuse, and where the page comes back
to."""

from __future__ import annotations

import html
import re
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import pytest
from fastapi.testclient import TestClient

from tests.unit.test_library_writers import READ_ONLY, _read_only
from tests.unit.test_print_jobs import _store
from tests.unit.test_webui_admin_packs import _config, _extract_csrf, _login_as_admin, _login_as_viewer
from omnichest3d import library_db
from omnichest3d.execution import content_index
from omnichest3d.execution.pack_scan import scan_pack
from omnichest3d.execution.run_state import UnitRecord
from omnichest3d.webui import library_lock as lib_lock
from omnichest3d.webui import routes_admin_pack_files
from omnichest3d.webui.app import create_app
from tests.said import said_by

FILES = {
    "Roof/Top_supported.stl": b"solid top",
    "Roof/Top_supported.lys": b"lychee scene",
    "Roof/Left_supported.stl": b"solid left",
    "Roof/_img_/Top_supported.jpg": b"jpeg top",
    "Walls/Deep/Brick.stl": b"solid brick",
    "Walls/Deep/Mortar.stl": b"solid mortar",
    "Base.stl": b"solid base",
}
HTMX = {"HX-Request": "true"}


@pytest.fixture
def config(tmp_path):
    return _config(tmp_path)


@pytest.fixture
def client(config):
    with TestClient(create_app(config)) as c:
        yield c


@pytest.fixture
def pack(client, config) -> tuple[int, Path, dict[str, int]]:
    """An admin logged in, and a pack."""
    _login_as_admin(client)
    dest = Path(config.stl_out_path) / "Fantasy" / "Cask N Play"
    for relative, data in FILES.items():
        (dest / relative).parent.mkdir(parents=True, exist_ok=True)
        (dest / relative).write_bytes(data)
    conn = library_db.connect(config.config_path)
    record = UnitRecord(
        unit_id="unit-cast", display_name="Cask N Play", kind="single_archive", sources=["/stl_dl/cast.zip"],
        destination_path=str(dest), outcome="extracted", marketing_strings_db_version=1,
    )
    pack_id = library_db.record_accepted_unit(conn, "run-1", record, scan_pack(dest))
    content_index.index_pack(conn, pack_id, dest)
    models = {m["relative_path"]: m["id"] for m in library_db.list_models(conn, pack_id)}
    conn.close()
    return pack_id, dest, models


def _text(page_html: str) -> str:
    return " ".join(html.unescape(re.sub(r"<[^>]+>", " ", page_html)).split())


def _said(response) -> dict[str, str]:
    assert response.status_code == 303
    url = urlsplit(response.headers["location"])
    # Where it lands, with what stays in the address, and what it says
    # there (webui/notices.py).
    return {"path": url.path, **{key: values[0] for key, values in parse_qs(url.query).items()}, **said_by(response)}


def _models(config, pack_id) -> set[str]:
    conn = library_db.connect(config.config_path)
    try:
        return {m["relative_path"] for m in library_db.list_models(conn, pack_id)}
    finally:
        conn.close()


def _post_files(client, pack_id, ids, folder="", token=None):
    token = token or _extract_csrf(client.get(f"/packs/{pack_id}").text)
    return client.post(
        f"/packs/{pack_id}/delete-models",
        data={"csrf_token": token, "ids": ids, "folder": folder},
        follow_redirects=False,
    )


def _post_folder(client, pack_id, folder, token=None):
    token = token or _extract_csrf(client.get(f"/packs/{pack_id}").text)
    return client.post(
        f"/packs/{pack_id}/delete-folder", data={"csrf_token": token, "folder": folder}, follow_redirects=False
    )


# --- the buttons -----------------------------------------------------------


def test_an_admin_has_delete_in_the_bar_and_in_a_folders_line(client, config, pack):
    pack_id, _, _ = pack
    top = client.get(f"/packs/{pack_id}").text
    assert f'formaction="/packs/{pack_id}/delete-models"' in top
    assert 'data-fetch-modal="Delete the selected files?"' in top
    # At the top it would be the whole pack: that is Delete pack.
    assert "/delete-folder" not in top

    inside = client.get(f"/packs/{pack_id}", params={"folder": "Walls/Deep"}).text
    assert f'href="/packs/{pack_id}/delete-folder?folder=Walls/Deep"' in inside
    assert "Delete this folder&hellip;" in inside
    # The folder the bar's Delete... comes back to rides in the list.
    assert '<input type="hidden" name="folder" value="Walls/Deep" form="model-selection">' in inside
    swapped = client.get(f"/packs/{pack_id}", params={"folder": "Walls/Deep"}, headers=HTMX).text
    assert "/delete-folder?folder=Walls/Deep" in swapped
    assert 'value="Walls/Deep" form="model-selection"' in swapped


def test_a_viewer_has_neither_and_is_refused_both(client, config, pack):
    pack_id, dest, models = pack
    _login_as_viewer(client, config)
    page = client.get(f"/packs/{pack_id}", params={"folder": "Walls/Deep"}).text
    assert "/delete-models" not in page and "/delete-folder" not in page
    token = _extract_csrf(page)
    assert client.get(f"/packs/{pack_id}/delete-models", params={"ids": [models["Base.stl"]]}).status_code == 403
    assert client.get(f"/packs/{pack_id}/delete-folder", params={"folder": "Walls"}).status_code == 403
    assert _post_files(client, pack_id, [models["Base.stl"]], token=token).status_code == 403
    assert _post_folder(client, pack_id, "Walls", token=token).status_code == 403
    assert (dest / "Base.stl").is_file() and (dest / "Walls").is_dir()


def test_a_read_only_library_offers_neither_and_says_why(client, config, pack, monkeypatch):
    pack_id, dest, models = pack
    _read_only(monkeypatch, Path(config.stl_out_path))
    page = client.get(f"/packs/{pack_id}", params={"folder": "Walls/Deep"}).text
    assert "/delete-models" not in page and "/delete-folder" not in page

    confirm = client.get(f"/packs/{pack_id}/delete-models", params={"ids": [models["Base.stl"]]}).text
    assert f"{READ_ONLY.replace('Models', 'stl_out')} deleted." in _text(confirm)
    assert 'action="/packs/' not in confirm
    said = _said(_post_files(client, pack_id, [models["Base.stl"]], token=_extract_csrf(page)))
    assert said["error"].endswith("so nothing in it can be deleted.")
    assert (dest / "Base.stl").is_file()


# --- the selected files ------------------------------------------------------


def test_the_pop_up_shows_each_file_and_what_goes_with_them(client, config, pack):
    pack_id, _, models = pack
    top, left = models["Roof/Top_supported.stl"], models["Roof/Left_supported.stl"]
    conn = library_db.connect(config.config_path)
    owner = library_db.get_user_id_by_name(conn, "owner")
    kid = library_db.add_user(conn, "kid", role="viewer")
    library_db.add_mark(conn, owner, "favorite", model_id=top)
    library_db.add_mark(conn, kid, "wishlist", model_id=left)
    library_db.set_model_printed_status(conn, left, "successful")
    job = _store(conn)
    plate = library_db.list_print_job_objects(conn, job)[0]["id"]
    library_db.set_print_job_object_link(conn, plate, model_id=left, pack_id=pack_id, link_state="unique")
    with conn:
        library_db.record_check(conn, top, ("empty", "holds a header and no triangles"))
    library_db.record_thumbnail(conn, left, b"webp")
    conn.close()

    page = client.get(
        f"/packs/{pack_id}/delete-models", params={"ids": [top, left], "folder": "Roof"}, headers=HTMX
    ).text
    text = _text(page)

    assert "<html" not in page  # the fragment alone, for the pop-up
    assert "Delete 2 files?" in text
    assert "permanently deletes these files on disk" in text
    assert "Left_supported.stl Roof" in text and "Top_supported.stl corrupted Roof" in text
    # The corrupted one's picture is the denied icon; the drawn one's, its thumbnail.
    assert "This file is corrupted, so its picture is not shown." in page
    assert f'src="/thumbnails/{left}?v=' in page
    assert "Files 2 (19 B)" in text
    assert "Marks Favorited by 1 person, wishlisted by 1 person" in text
    assert "Set on them A printed status on 1" in text
    assert "Prints 1 print job loses its link to them" in text
    assert f'action="/packs/{pack_id}/delete-models"' in page
    assert f'name="ids" value="{top}"' in page and f'name="ids" value="{left}"' in page
    assert '<input type="hidden" name="folder" value="Roof">' in page
    assert "Delete 2 files</button>" in page

    # Without JavaScript, the same page whole.
    whole = client.get(f"/packs/{pack_id}/delete-models", params={"ids": [top]}).text
    assert "<html" in whole and "Delete files from “Cask N Play”?" in whole


def test_every_model_of_the_pack_points_at_delete_pack(client, config, pack):
    pack_id, dest, models = pack
    page = client.get(f"/packs/{pack_id}/delete-models", params={"ids": list(models.values())}).text
    assert "These are all of the pack’s models. Delete the pack instead." in _text(page)
    assert f'href="/packs/{pack_id}/delete/confirm"' in page
    assert "/delete-models\"" not in page.split("These are all")[1]

    said = _said(_post_files(client, pack_id, list(models.values())))
    assert said["error"] == "These are all of the pack's models. Delete the pack instead."
    assert all((dest / relative).is_file() for relative in FILES)


def test_too_many_or_none_left_are_said(client, config, pack, monkeypatch):
    pack_id, dest, models = pack
    monkeypatch.setattr(routes_admin_pack_files, "MAX_DELETE", 2)
    three = [models["Base.stl"], models["Roof/Left_supported.stl"], models["Walls/Deep/Brick.stl"]]
    many = client.get(f"/packs/{pack_id}/delete-models", params={"ids": three}).text
    assert "Delete takes up to 2 files at a time, and 3 are selected." in _text(many)
    assert _said(_post_files(client, pack_id, three))["error"] == "Delete takes up to 2 files at a time."
    assert (dest / "Base.stl").is_file()
    gone = client.get(f"/packs/{pack_id}/delete-models", params={"ids": [999999]}).text
    assert "None of the selected models is in this pack anymore." in _text(gone)
    stale = client.get(f"/packs/{pack_id}/delete-models", params={"ids": [models["Base.stl"], 999999]}).text
    assert "1 of the selected models is no longer in this pack." in _text(stale)


def test_deleting_comes_back_to_the_folder_with_the_ticks_cleared(client, config, pack):
    pack_id, dest, models = pack
    said = _said(_post_files(client, pack_id, [models["Roof/Top_supported.stl"]], folder="Roof"))

    assert said == {
        "path": f"/packs/{pack_id}",
        "folder": "Roof",
        "notice": "Deleted Top_supported.stl.",
        "models": "clear",
    }
    assert not (dest / "Roof/Top_supported.stl").exists()
    assert (dest / "Roof/_img_/Top_supported.jpg").is_file()  # the .lys draws it too
    assert "Roof/Top_supported.stl" not in _models(config, pack_id)
    assert client.app.state.library_lock.holder is None
    page = client.get(said["path"], params={k: v for k, v in said.items() if k != "path"}).text
    assert "Deleted Top_supported.stl." in page


def test_a_folder_the_delete_emptied_is_not_come_back_to(client, config, pack):
    pack_id, dest, models = pack
    ids = [models["Walls/Deep/Brick.stl"], models["Walls/Deep/Mortar.stl"]]
    said = _said(_post_files(client, pack_id, ids, folder="Walls/Deep"))
    assert "folder" not in said  # Walls went too, with nothing left in it
    assert said["notice"] == "Deleted 2 files."
    assert not (dest / "Walls").exists()


def test_a_file_changed_since_it_was_read_is_kept_and_named(client, config, pack):
    pack_id, dest, models = pack
    (dest / "Base.stl").write_bytes(b"solid base, replaced")
    said = _said(_post_files(client, pack_id, [models["Base.stl"], models["Roof/Left_supported.stl"]]))
    assert said["error"] == (
        "Deleted Left_supported.stl. Not deleted: Base.stl (it changed since the library last read it)."
        " Press Read again, then delete it."
    )
    assert (dest / "Base.stl").is_file()


def test_a_busy_library_deletes_nothing(client, config, pack):
    pack_id, dest, models = pack
    token = _extract_csrf(client.get(f"/packs/{pack_id}").text)
    client.app.state.library_lock.take(lib_lock.RUN)
    said = _said(_post_files(client, pack_id, [models["Base.stl"]], token=token))
    assert "a run" in said["error"]
    said = _said(_post_folder(client, pack_id, "Walls", token=token))
    assert "a run" in said["error"]
    assert (dest / "Base.stl").is_file() and (dest / "Walls").is_dir()


def test_a_delete_needs_its_csrf_token(client, config, pack):
    pack_id, dest, models = pack
    assert _post_files(client, pack_id, [models["Base.stl"]], token="forged").status_code == 403
    assert _post_folder(client, pack_id, "Walls", token="forged").status_code == 403
    assert (dest / "Base.stl").is_file() and (dest / "Walls").is_dir()


# --- a folder --------------------------------------------------------------


def test_the_folder_pop_up_shows_what_it_holds(client, config, pack):
    pack_id, _, models = pack
    conn = library_db.connect(config.config_path)
    library_db.record_thumbnail(conn, models["Walls/Deep/Brick.stl"], b"webp")
    library_db.set_pack_cover(conn, pack_id, "Walls/Deep/cover.jpg", "admin", "sha1")
    conn.close()

    page = client.get(f"/packs/{pack_id}/delete-folder", params={"folder": "Walls/Deep"}, headers=HTMX).text
    text = _text(page)

    assert "Delete the folder “Deep”?" in text
    assert "permanently deletes the folder and everything in it" in text
    assert "Folder Walls/Deep" in text
    assert "Models 2 (23 B)" in text
    assert "Files 2 in all (23 B)" in text
    assert "Marks none Set on them none Prints none" in text
    assert "Cover In this folder: the pack gets another, if it has one" in text
    assert f'src="/thumbnails/{models["Walls/Deep/Brick.stl"]}?v=' in page
    assert "Pictures of 1 of its 2 models." in text
    assert f'action="/packs/{pack_id}/delete-folder"' in page
    assert '<input type="hidden" name="folder" value="Walls/Deep">' in page


def test_the_folder_pop_up_refuses_the_top_and_no_folder(client, config, pack):
    pack_id, _, _ = pack
    assert client.get(f"/packs/{pack_id}/delete-folder", params={"folder": ""}).status_code == 404
    assert client.get(f"/packs/{pack_id}/delete-folder", params={"folder": "Nowhere"}).status_code == 404
    assert client.get("/packs/999999/delete-folder", params={"folder": "Walls"}).status_code == 404


def test_deleting_a_folder_comes_back_to_the_one_above(client, config, pack):
    pack_id, dest, _ = pack
    (dest / "Walls/keep.txt").write_bytes(b"kept")
    said = _said(_post_folder(client, pack_id, "Walls/Deep"))
    assert said == {
        "path": f"/packs/{pack_id}",
        "folder": "Walls",
        "notice": "Deleted the folder “Deep”: 2 models.",
        "models": "clear",
    }
    assert not (dest / "Walls/Deep").exists() and (dest / "Walls/keep.txt").is_file()
    assert not any(path.startswith("Walls/") for path in _models(config, pack_id))
    assert client.app.state.library_lock.holder is None


def test_a_folder_out_of_the_pack_or_gone_is_refused(client, config, pack):
    pack_id, dest, _ = pack
    for folder in ("../../Fantasy", "/etc", "Roof/../..", ".."):
        said = _said(_post_folder(client, pack_id, folder))
        assert said["error"] == "This folder is not inside the pack.", folder
    said = _said(_post_folder(client, pack_id, "Nowhere"))
    assert said["error"] == "This folder is not in the pack anymore."
    assert dest.is_dir() and (dest / "Roof").is_dir()


def _indexed(config, pack_id) -> set[str]:
    conn = library_db.connect(config.config_path)
    try:
        return {r[0] for r in conn.execute("SELECT relative_path FROM pack_files WHERE pack_id = ?", (pack_id,))}
    finally:
        conn.close()


def _on_disk(dest: Path) -> set[str]:
    return {path.relative_to(dest).as_posix() for path in dest.rglob("*")}


@pytest.mark.parametrize("folder", ["./Walls", "Walls//Deep", "Walls/./Deep", "./Walls/Deep", "/Walls", "./Roof"])
def test_a_folder_spelt_otherwise_than_the_page_spells_it_is_refused(client, config, pack, folder):
    """`./A` or `A//B` reach the folder on disk and no row below it - the
    files would go, every row would stay, and the every-model refusal
    would be passed by. Refused, with nothing gone."""
    pack_id, dest, _ = pack
    disk, models, indexed = _on_disk(dest), _models(config, pack_id), _indexed(config, pack_id)

    assert client.get(f"/packs/{pack_id}/delete-folder", params={"folder": folder}).status_code == 404
    said = _said(_post_folder(client, pack_id, folder))

    assert said == {"path": f"/packs/{pack_id}", "error": "This folder is not inside the pack."}
    assert _on_disk(dest) == disk
    assert _models(config, pack_id) == models and _indexed(config, pack_id) == indexed
    assert client.app.state.library_lock.holder is None


def test_a_spelling_that_takes_every_model_is_refused_not_deleted(client, config, tmp_path):
    """A pack of one folder, spelt with `./`, would otherwise lose every
    file and keep both rows."""
    _login_as_admin(client)
    dest = Path(config.stl_out_path) / "Fantasy" / "One Folder"
    (dest / "E").mkdir(parents=True)
    (dest / "E/a.stl").write_bytes(b"solid a")
    (dest / "E/b.stl").write_bytes(b"solid b")
    conn = library_db.connect(config.config_path)
    record = UnitRecord(unit_id="u", display_name="One Folder", kind="single_archive", sources=["/x.zip"],
                        destination_path=str(dest), outcome="extracted", marketing_strings_db_version=1)
    pack_id = library_db.record_accepted_unit(conn, "run-1", record, scan_pack(dest))
    content_index.index_pack(conn, pack_id, dest)
    conn.close()

    assert _said(_post_folder(client, pack_id, "./E"))["error"] == "This folder is not inside the pack."
    assert _said(_post_folder(client, pack_id, "E"))["error"].endswith("Delete the pack instead.")
    assert (dest / "E/a.stl").is_file() and (dest / "E/b.stl").is_file()
    assert _models(config, pack_id) == {"E/a.stl", "E/b.stl"}


@pytest.mark.parametrize(
    ("folder", "said"),
    [
        ("Roof/_img_", "This is a previews folder: its pictures go with their models."),
        ("_img_", "This is a previews folder: its pictures go with their models."),
        ("__MACOSX", "A Mac left this folder behind: the Libraries page removes Mac leftovers."),
        ("Roof/__MACOSX/Roof", "A Mac left this folder behind: the Libraries page removes Mac leftovers."),
    ],
)
def test_the_previews_folder_is_not_offered_or_deleted(client, config, pack, folder, said):
    """The pack page never lists a previews folder, but `?folder=_img_`
    drew the button, and the delete took the archive's own picture and
    every preview, which nothing draws again."""
    pack_id, dest, _ = pack
    (dest / "_img_").mkdir(exist_ok=True)
    (dest / "_img_/Base.jpg").write_bytes(b"jpeg base")
    (dest / "__MACOSX/Roof").mkdir(parents=True)
    (dest / "__MACOSX/Roof/._Top_supported.stl").write_bytes(b"\x00\x05\x16\x07fork")
    (dest / "Roof/__MACOSX/Roof").mkdir(parents=True)
    disk, models = _on_disk(dest), _models(config, pack_id)

    page = client.get(f"/packs/{pack_id}", params={"folder": folder}).text
    assert "/delete-folder" not in page and "Delete this folder" not in page
    assert client.get(f"/packs/{pack_id}/delete-folder", params={"folder": folder}).status_code == 404
    assert _said(_post_folder(client, pack_id, folder)) == {"path": f"/packs/{pack_id}", "error": said}
    assert _on_disk(dest) == disk and _models(config, pack_id) == models


def test_a_folder_the_library_holds_nothing_below_has_no_button(client, config, pack):
    """A folder put on disk since the library read the pack - or none at
    all - is not one the page offers to delete, and its delete goes
    nowhere near the share."""
    pack_id, dest, _ = pack
    (dest / "Later").mkdir()
    (dest / "Later/new.stl").write_bytes(b"solid new")
    for folder in ("Later", "Nowhere"):
        page = client.get(f"/packs/{pack_id}", params={"folder": folder}).text
        assert "/delete-folder" not in page, folder
        assert client.get(f"/packs/{pack_id}/delete-folder", params={"folder": folder}).status_code == 404
        said = _said(_post_folder(client, pack_id, folder))
        assert said["error"] == "This folder is not in the pack anymore.", folder
    assert (dest / "Later/new.stl").is_file()
    # A folder the library does know keeps its button, trailing slash and all.
    assert "/delete-folder?folder=Roof" in client.get(f"/packs/{pack_id}", params={"folder": "Roof"}).text
    assert client.get(f"/packs/{pack_id}/delete-folder", params={"folder": "Roof/"}).status_code == 200


def test_a_folder_holding_a_file_put_in_since_says_to_read_it_again(client, config, pack):
    """Nothing goes, and the page comes back to the folder saying why and
    what to press."""
    pack_id, dest, _ = pack
    (dest / "Walls/Deep/extra.stl").write_bytes(b"solid extra")
    models = _models(config, pack_id)

    said = _said(_post_folder(client, pack_id, "Walls/Deep"))

    assert said == {
        "path": f"/packs/{pack_id}",
        "folder": "Walls/Deep",
        "error": "“Deep” holds 1 file the library has not read, or that changed since: "
        "press Read again, then delete it.",
    }
    assert (dest / "Walls/Deep/Brick.stl").is_file() and (dest / "Walls/Deep/extra.stl").is_file()
    assert _models(config, pack_id) == models
    assert client.app.state.library_lock.holder is None


def test_the_folder_pop_up_says_a_print_recorded_in_it_is_forgotten(client, config, pack):
    """What goes includes a print job whose file is in the folder - the
    next print scan forgets it and its links."""
    pack_id, dest, _ = pack
    (dest / "Walls/Deep/plate.gcode").write_bytes(b"; generated by PrusaSlicer\n")
    conn = library_db.connect(config.config_path)
    _store(conn, path=str(dest / "Walls/Deep/plate.gcode"))
    conn.close()

    text = _text(client.get(f"/packs/{pack_id}/delete-folder", params={"folder": "Walls"}, headers=HTMX).text)
    pack_text = _text(client.get(f"/packs/{pack_id}/delete/confirm", headers=HTMX).text)

    assert "Prints 1 print job recorded in this folder is forgotten at the next print scan" in text
    assert "Prints 1 print job recorded in it is forgotten at the next print scan" in pack_text
