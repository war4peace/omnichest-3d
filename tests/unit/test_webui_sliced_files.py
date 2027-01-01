"""The Sliced files tab of the pack page (architecture.md, "Documents and
sliced files"): which files it lists, a file downloaded, and the selected ones
as one ZIP. What it shares with the Documents tab is tested in
test_webui_documents.py."""

import io
import re
import zipfile
from pathlib import Path

from omnichest3d import library_db
from omnichest3d.constants import MODEL_EXTS, PRINT_FILE_EXTS
from omnichest3d.execution import content_index
from omnichest3d.webui import pack_file_tabs
from omnichest3d.webui.auth import hash_password
from tests.unit.test_webui_documents import HTMX, _conn, _listed, _pack
from tests.unit.test_webui_model_selection import _seed_pack as _models_only
from tests.unit.test_webui_model_selection import client, config  # noqa: F401

_FILES = {
    "gcode/tower.gcode": b"G1 X1", "gcode/PLA/tower_0.2.BGCODE": b"GCDE" * 512, "resin/tower.ctb": b"\x86\x00",
    "README.txt": b"Hello",
}


def _tab(client, pack_id, headers=None, **params):  # noqa: F811
    answer = client.get(f"/packs/{pack_id}", params={"tab": "sliced", **params}, headers=headers)
    assert answer.status_code == 200
    return answer.text


def _downloads(page) -> list[str]:
    return re.findall(r'<a href="([^"]+/download)"', page)


def _keys(page) -> dict[str, str]:
    return dict(zip(_listed(page), re.findall(r'name="ids"\s+value="([^"]+)"', page), strict=True))


def test_a_pack_with_sliced_files_has_a_tab_for_them_after_its_documents(client, config):  # noqa: F811
    pack_id = _pack(config, _FILES)
    without = _pack(config, {"README.txt": b"Hello"}, name="plain")

    page = client.get(f"/packs/{pack_id}").text
    assert re.findall(r">([A-Z][a-z ]+ \(\d+\))</a>", page) == ["Models (1)", "Documents (1)", "Sliced files (3)"]
    assert _listed(page) == ["parts/tower.stl"]
    assert "Sliced files" not in client.get(f"/packs/{without}").text
    assert _listed(_tab(client, without)) == ["parts/tower.stl"], "an address kept from before"

    page = _tab(client, pack_id)
    assert _listed(page) == ["gcode/PLA/tower_0.2.BGCODE", "gcode/tower.gcode", "resin/tower.ctb"]
    assert '<td class="size-cell">2 KB</td>' in page
    # The browser cannot show one, so its name leads nowhere.
    assert "/view/" not in page and "data-fetch-modal=\"gcode" not in page


def test_every_sliced_format_is_told_by_the_end_of_its_name_alone(client, config):  # noqa: F811
    assert not PRINT_FILE_EXTS & MODEL_EXTS, "a file is in one tab"
    # Two slicers' plates in the container of a 3MF beside the formats.
    sliced = {f"all/part.v2.{ext}": b"x" for ext in PRINT_FILE_EXTS}
    sliced |= {"plate.gcode.3mf": b"PK", "all/Tower_plate_2.GCODE.3MF": b"PK"}
    others = {
        "gcode": b"x", "all/g": b"x", "tower.gcode.txt": b"x", "a.gcode/notes.csv": b"x", "tower_gcode": b"x",
        "tower.3mf": b"PK", "tower_gcode.3mf": b"PK", "tower.gcode.3mf/notes.csv": b"x", "tower.gcode.bak": b"x",
    }
    pack_id = _pack(config, sliced | others)
    conn = _conn(config)
    try:
        rows = library_db.list_files_of_kind(conn, pack_id, library_db.SLICED_FILES)
        assert {row["relative_path"] for row in rows} == set(sliced)
        assert library_db.count_files_of_kind(conn, pack_id, library_db.SLICED_FILES) == len(sliced)
    finally:
        conn.close()


def test_a_plate_in_the_container_of_a_3mf_is_a_sliced_file_and_no_model(client, config):  # noqa: F811
    """Bambu Studio's `.gcode.3mf` holds G-code, and its place for the model is
    empty; a project, whose name ends in `.3mf` alone, holds its model."""
    pack_id, models = _models_only(
        config, "mask", ("Mask.3mf", "Mask - GCODE.gcode.3mf", "gcode/Mask_plate_1.GCODE.3MF")
    )
    assert set(models) == {"Mask.3mf"}
    conn = _conn(config)
    try:
        content_index.index_pack(conn, pack_id, Path(config.stl_out_path) / "mask")
    finally:
        conn.close()

    page = client.get(f"/packs/{pack_id}").text
    assert re.findall(r">([A-Z][a-z ]+ \(\d+\))</a>", page) == ["Models (1)", "Sliced files (2)"]
    assert _listed(page) == ["Mask.3mf"]
    page = _tab(client, pack_id)
    assert _listed(page) == ["Mask - GCODE.gcode.3mf", "gcode/Mask_plate_1.GCODE.3MF"]
    assert re.findall(r'<div class="file-kind">([^<]+)</div>', page) == ["GCODE", "GCODE"]
    answer = client.get(_downloads(page)[0])
    assert answer.content == b"content of Mask - GCODE.gcode.3mf"
    assert answer.headers["content-type"] == "application/octet-stream"


def test_the_search_and_the_folder_hold_for_all_three_tabs(client, config):  # noqa: F811
    pack_id = _pack(config, _FILES)

    page = _tab(client, pack_id, q="tower", folder="gcode")
    assert _listed(page) == ["gcode/PLA/tower_0.2.BGCODE", "gcode/tower.gcode"]
    assert re.findall(r"\((\d+ of \d+)\)</a>", page) == ["0 of 1", "0 of 1", "2 of 3"]
    assert '<input type="hidden" name="tab" value="sliced" form="pack-filter">' in page
    assert re.search(r'folder=gcode%2FPLA"[^>]*>PLA</a>\s*<span class="folder-count">1</span>', page)
    assert "No sliced files in this pack match" in _tab(client, pack_id, q="nothing")
    assert "No sliced files in this folder." in _tab(client, pack_id, folder="parts")


def test_a_long_list_of_sliced_files_arrives_in_parts(client, config, monkeypatch):  # noqa: F811
    monkeypatch.setattr(pack_file_tabs, "PAGE_SIZE", 2)
    pack_id = _pack(config, _FILES)
    page = _tab(client, pack_id)
    asked = re.search(r'hx-get="([^"]*chunk=1[^"]*)"', page)[1].replace("&amp;", "&")
    assert _listed(client.get(asked, headers=HTMX).text) == ["resin/tower.ctb"]


def test_a_sliced_file_is_downloaded_as_it_is_and_the_selected_as_one_zip(client, config, monkeypatch):  # noqa: F811
    pack_id = _pack(config, _FILES)
    page = _tab(client, pack_id)
    keys = _keys(page)

    answer = client.get(_downloads(page)[1])
    assert answer.content == b"G1 X1" and 'filename="tower.gcode"' in answer.headers["content-disposition"]
    assert answer.headers["content-type"] == "application/octet-stream"

    def ask(*ids):
        return client.get(f"/packs/{pack_id}/download-sliced", params={"ids": ids})

    # A key of the other tab names nothing here.
    readme = _keys(client.get(f"/packs/{pack_id}?tab=documents").text)["README.txt"]
    answer = ask(keys["gcode/tower.gcode"], keys["resin/tower.ctb"], readme)
    with zipfile.ZipFile(io.BytesIO(answer.content)) as z:
        assert sorted(z.namelist()) == ["castle/gcode/tower.gcode", "castle/resin/tower.ctb"]
    assert "castle%20-%202%20sliced%20files.zip" in answer.headers["content-disposition"]
    assert client.get(f"/packs/{pack_id}/sliced/{readme}/download").status_code == 404

    page = ask().text
    assert "Select the sliced files to download first." in page and "Select gcode/tower.gcode" in page
    monkeypatch.setattr(pack_file_tabs, "MAX_ZIP", 1)
    page = ask(*keys.values()).text
    assert "A ZIP of selected sliced files holds up to 1, and 3 are selected." in page
    for name in ("gcode/tower.gcode", "resin/tower.ctb"):
        (Path(config.stl_out_path) / "castle" / name).unlink()
    assert client.get(f"/packs/{pack_id}/sliced/{keys['gcode/tower.gcode']}/download").status_code == 404


def test_a_viewer_downloads_sliced_files_but_none_of_a_hidden_pack(client, config):  # noqa: F811
    shown, secret = _pack(config, _FILES), _pack(config, _FILES, name="secret")
    theirs = _downloads(_tab(client, secret))
    assert len(theirs) == 3 and {client.get(address).status_code for address in theirs} == {200}
    conn = _conn(config)
    library_db.set_pack_hidden(conn, [secret], hidden=True)
    library_db.set_user_password_hash(
        conn, library_db.add_user(conn, "family", role="viewer"), hash_password("familypass123")
    )
    conn.commit()
    conn.close()
    client.cookies.clear()
    csrf = re.search(r'name="csrf_token" value="([^"]+)"', client.get("/login").text)[1]
    client.post("/login", data={"display_name": "family", "password": "familypass123", "csrf_token": csrf})

    assert {client.get(address).status_code for address in _downloads(_tab(client, shown))} == {200}
    for address in (*theirs, f"/packs/{secret}/download-sliced?ids=x", f"/packs/{secret}?tab=sliced"):
        assert client.get(address, follow_redirects=False).status_code == 404, address
