import errno
import io
import logging
import os
import re
import threading
import time
import zipfile
from pathlib import Path
from urllib.parse import unquote

import numpy as np
import pytest
from fastapi.testclient import TestClient
from stl import mesh as stl_mesh

from omnichest3d import library_db, orientation
from omnichest3d.config import Config
from omnichest3d.execution.pack_scan import scan_pack
from omnichest3d.execution.run_state import UnitRecord
from omnichest3d.webui import downloads
from omnichest3d.webui.app import create_app
from tests.said import said_by

_TURN_X = orientation.to_code(orientation.TURNS["x"])  # one +90 about X


def _config(tmp_path) -> Config:
    return Config(
        stl_dl_path=tmp_path / "stl_dl",
        stl_tmp_path=tmp_path / "stl_tmp",
        stl_out_path=tmp_path / "stl_out",
        config_path=tmp_path / "config",
        log_level="INFO",
        free_space_floor_gb=50.0,
        free_space_safety_margin=1.15,
    )


@pytest.fixture
def config(tmp_path):
    return _config(tmp_path)


@pytest.fixture
def client(config):
    with TestClient(create_app(config)) as c:
        yield c


def _extract_csrf(html: str) -> str:
    match = re.search(r'name="csrf_token" value="([^"]+)"', html)
    assert match
    return match.group(1)


def _login(client, display_name="owner", password="testpass123"):
    r = client.get("/setup")
    csrf = _extract_csrf(r.text)
    client.post(
        "/setup",
        data={
            "display_name": display_name,
            "password": password,
            "confirm_password": password,
            "csrf_token": csrf,
        },
        follow_redirects=False,
    )


def _seed_pack(config, tmp_path, name, files: dict[str, bytes]):
    conn = library_db.connect(config.config_path)
    library_db.initialize_schema(conn)
    dest = tmp_path / "stl_out" / name
    dest.mkdir(parents=True)
    for rel, content in files.items():
        path = dest / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(content)
    record = UnitRecord(
        unit_id=f"unit-{name}",
        display_name=name,
        kind="single_archive",
        sources=["/stl_dl/x.zip"],
        destination_path=str(dest),
        outcome="extracted",
        marketing_strings_db_version=1,
    )
    pack_id = library_db.record_accepted_unit(conn, "run-1", record, scan_pack(Path(record.destination_path)))
    conn.close()
    return pack_id


def test_iter_pack_files_prefixes_and_excludes_img(tmp_path):
    root = tmp_path / "pack"
    (root / "sub").mkdir(parents=True)
    (root / "sub" / "model.stl").write_bytes(b"stl-bytes")
    (root / "_img_").mkdir()
    (root / "_img_" / "model.png").write_bytes(b"png-bytes")
    (root / "sub" / "_img_").mkdir()
    (root / "sub" / "_img_" / "model.png").write_bytes(b"png-bytes-2")

    files = downloads.iter_pack_files(root, "cool pack")

    arcnames = sorted(arcname for _, arcname in files)
    assert arcnames == ["cool pack/sub/model.stl"]


def test_iter_pack_files_skips_a_symlink_that_escapes_the_root(tmp_path):
    # The zip walker used a bare is_file(), which follows a symlink out of
    # the pack. An escaping link is dropped; a real file and a link that
    # stays inside are both kept.
    secret = tmp_path / "secret.txt"
    secret.write_bytes(b"secret")
    root = tmp_path / "pack"
    root.mkdir()
    (root / "real.stl").write_bytes(b"real")
    (root / "escape.stl").symlink_to(secret)
    (root / "inside.stl").symlink_to(root / "real.stl")

    arcnames = sorted(arcname for _, arcname in downloads.iter_pack_files(root, "pack"))

    assert arcnames == ["pack/inside.stl", "pack/real.stl"]


def test_content_disposition_ascii_plain():
    assert downloads.content_disposition("model.stl") == 'attachment; filename="model.stl"'


def test_content_disposition_non_ascii_uses_star_form():
    value = downloads.content_disposition("dragón.stl")
    assert value.startswith("attachment; filename*=utf-8''")
    assert "dragón" not in value


def test_download_model_returns_bytes_and_header(client, config, tmp_path):
    _login(client)
    pack_id = _seed_pack(config, tmp_path, "cool pack", {"model.stl": b"solid stub bytes"})
    conn = library_db.connect(config.config_path)
    model_id = library_db.list_models(conn, pack_id)[0]["id"]
    conn.close()

    r = client.get(f"/packs/{pack_id}/download/{model_id}")

    assert r.status_code == 200
    assert r.content == b"solid stub bytes"
    assert "attachment" in r.headers["content-disposition"]
    assert "model.stl" in r.headers["content-disposition"]


def test_download_model_404_for_mismatched_pack(client, config, tmp_path):
    _login(client)
    pack_id = _seed_pack(config, tmp_path, "cool pack", {"model.stl": b"x"})
    conn = library_db.connect(config.config_path)
    model_id = library_db.list_models(conn, pack_id)[0]["id"]
    conn.close()

    r = client.get(f"/packs/999999/download/{model_id}")
    assert r.status_code == 404

    r2 = client.get(f"/packs/{pack_id}/download/999999")
    assert r2.status_code == 404


def test_download_model_404_for_an_escaping_symlink(client, config, tmp_path):
    # A downloaded archive can plant a symlink that unzip writes verbatim.
    # is_file() follows it; ensure_within resolves both sides and refuses
    # one reaching outside the pack.
    _login(client)
    secret = tmp_path / "secret.txt"
    secret.write_bytes(b"TOP SECRET - bcrypt hashes live here")
    pack_id = _seed_pack(config, tmp_path, "cool pack", {"model.stl": b"placeholder"})
    conn = library_db.connect(config.config_path)
    model_id = library_db.list_models(conn, pack_id)[0]["id"]
    conn.close()

    planted = tmp_path / "stl_out" / "cool pack" / "model.stl"
    planted.unlink()
    planted.symlink_to(secret)  # absolute target, as `unzip -o` writes it

    r = client.get(f"/packs/{pack_id}/download/{model_id}")
    assert r.status_code == 404
    assert b"TOP SECRET" not in r.content


def test_download_model_404_for_a_relative_escape_symlink(client, config, tmp_path):
    _login(client)
    secret = tmp_path / "secret.txt"
    secret.write_bytes(b"TOP SECRET")
    pack_id = _seed_pack(config, tmp_path, "cool pack", {"model.stl": b"placeholder"})
    conn = library_db.connect(config.config_path)
    model_id = library_db.list_models(conn, pack_id)[0]["id"]
    conn.close()

    planted = tmp_path / "stl_out" / "cool pack" / "model.stl"
    planted.unlink()
    planted.symlink_to(Path("..") / ".." / "secret.txt")  # relative escape

    r = client.get(f"/packs/{pack_id}/download/{model_id}")
    assert r.status_code == 404
    assert b"TOP SECRET" not in r.content


def test_download_model_serves_a_symlink_that_stays_inside_the_pack(client, config, tmp_path):
    # ensure_within resolves both sides, so a link pointing WITHIN the pack
    # is legitimate content and still downloads - the guard refuses escape,
    # not symlinks.
    _login(client)
    pack_id = _seed_pack(
        config, tmp_path, "cool pack", {"real.stl": b"REAL MODEL", "model.stl": b"placeholder"}
    )
    conn = library_db.connect(config.config_path)
    model_id = next(
        m["id"] for m in library_db.list_models(conn, pack_id) if m["relative_path"] == "model.stl"
    )
    conn.close()

    linked = tmp_path / "stl_out" / "cool pack" / "model.stl"
    linked.unlink()
    linked.symlink_to(tmp_path / "stl_out" / "cool pack" / "real.stl")

    r = client.get(f"/packs/{pack_id}/download/{model_id}")
    assert r.status_code == 200
    assert r.content == b"REAL MODEL"
    assert "model.stl" in r.headers["content-disposition"]


# --- the full-size preview route ---
#
# This route joins `_img_/<stem>.jpg` onto the pack folder, and must not
# serve whatever that resolves to.


def _pack_with_a_model(config, tmp_path):
    pack_id = _seed_pack(config, tmp_path, "cool pack", {"model.stl": b"placeholder"})
    conn = library_db.connect(config.config_path)
    model_id = library_db.list_models(conn, pack_id)[0]["id"]
    conn.close()
    img_dir = tmp_path / "stl_out" / "cool pack" / "_img_"
    img_dir.mkdir()
    return pack_id, model_id, img_dir


def _secret_file(tmp_path) -> Path:
    secret = tmp_path / "secret.db"
    secret.write_bytes(b"SQLite format 3\x00 TOP SECRET")
    return secret


def test_the_preview_route_404s_for_a_link_out_of_the_pack(client, config, tmp_path):
    _login(client)
    pack_id, model_id, img_dir = _pack_with_a_model(config, tmp_path)
    (img_dir / "model.jpg").symlink_to(_secret_file(tmp_path))  # absolute, as 7z writes it

    r = client.get(f"/packs/{pack_id}/preview/{model_id}")

    assert r.status_code == 404
    assert b"TOP SECRET" not in r.content


def test_the_preview_route_404s_for_a_relative_link_out_of_the_pack(client, config, tmp_path):
    _login(client)
    pack_id, model_id, img_dir = _pack_with_a_model(config, tmp_path)
    _secret_file(tmp_path)
    (img_dir / "model.jpg").symlink_to(Path("..") / ".." / ".." / "secret.db")

    r = client.get(f"/packs/{pack_id}/preview/{model_id}")

    assert r.status_code == 404
    assert b"TOP SECRET" not in r.content


def test_the_preview_route_404s_when_the_img_folder_is_a_link(client, config, tmp_path):
    _login(client)
    pack_id, model_id, img_dir = _pack_with_a_model(config, tmp_path)
    img_dir.rmdir()
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    (elsewhere / "model.jpg").write_bytes(b"\xff\xd8\xff TOP SECRET")
    img_dir.symlink_to(elsewhere)

    r = client.get(f"/packs/{pack_id}/preview/{model_id}")

    assert r.status_code == 404
    assert b"TOP SECRET" not in r.content


def test_an_escaping_jpg_does_not_hide_a_real_png(client, config, tmp_path):
    """A refused candidate counts as absent, so the next suffix is tried."""
    _login(client)
    pack_id, model_id, img_dir = _pack_with_a_model(config, tmp_path)
    (img_dir / "model.jpg").symlink_to(_secret_file(tmp_path))
    (img_dir / "model.png").write_bytes(b"\x89PNG\r\n\x1a\nreal preview")

    r = client.get(f"/packs/{pack_id}/preview/{model_id}")

    assert r.status_code == 200
    assert r.content == b"\x89PNG\r\n\x1a\nreal preview"
    assert r.headers["content-type"] == "image/png"


def test_the_preview_route_still_serves_a_real_preview(client, config, tmp_path):
    _login(client)
    pack_id, model_id, img_dir = _pack_with_a_model(config, tmp_path)
    (img_dir / "model.jpg").write_bytes(b"\xff\xd8\xffreal preview")

    r = client.get(f"/packs/{pack_id}/preview/{model_id}")

    assert r.status_code == 200
    assert r.content == b"\xff\xd8\xffreal preview"
    assert r.headers["content-type"] == "image/jpeg"


def _seed_real(config, tmp_path, name, model, writer):
    """A pack with one real model file on disk (written by `writer`), so
    the upright bake has geometry to load. Returns (pack_id, model_id)."""
    conn = library_db.connect(config.config_path)
    library_db.initialize_schema(conn)
    dest = tmp_path / "stl_out" / name
    dest.mkdir(parents=True)
    writer(dest / model)
    record = UnitRecord(
        unit_id=f"unit-{name}", display_name=name, kind="single_archive",
        sources=["/stl_dl/x.zip"], destination_path=str(dest), outcome="extracted",
        marketing_strings_db_version=1,
    )
    pack_id = library_db.record_accepted_unit(conn, "run-1", record, scan_pack(dest))
    model_id = next(
        m["id"] for m in library_db.list_models(conn, pack_id) if m["relative_path"] == model
    )
    conn.close()
    return pack_id, model_id


def test_download_upright_bakes_the_saved_orientation(client, config, tmp_path, cube_stl):
    """?upright=1 on a model with a saved turn streams a binary-STL copy
    whose vertices are turned, labelled -upright.stl, while the file on
    disk is left byte-for-byte alone."""
    _login(client)
    pack_id, model_id = _seed_real(config, tmp_path, "cool pack", "model.stl", cube_stl)
    on_disk = (tmp_path / "stl_out" / "cool pack" / "model.stl").read_bytes()
    conn = library_db.connect(config.config_path)
    library_db.set_model_orientation(conn, model_id, _TURN_X)
    conn.close()

    r = client.get(f"/packs/{pack_id}/download/{model_id}?upright=1")

    assert r.status_code == 200
    assert "model-upright.stl" in r.headers["content-disposition"]
    baked = stl_mesh.Mesh.from_file("m.stl", fh=io.BytesIO(r.content)).vectors
    original = stl_mesh.Mesh.from_file("m.stl", fh=io.BytesIO(on_disk)).vectors
    expected = orientation.apply(original.astype(np.float32), _TURN_X)
    np.testing.assert_array_equal(baked, expected)
    assert not np.array_equal(baked, original)  # the turn moved it
    # The file on disk is untouched - the correction is DB-only.
    assert (tmp_path / "stl_out" / "cool pack" / "model.stl").read_bytes() == on_disk


def test_an_upright_copy_over_the_mesh_cache_s_cap_is_sent_and_not_kept(tmp_path, cube_stl):
    """The upright download has no viewer limit, so a mesh over the
    cache's cap reached the prune that removed every other entry and
    then the mesh, and the answer was a 500."""
    import dataclasses

    from omnichest3d.webui import mesh_cache

    config = dataclasses.replace(_config(tmp_path), viewer_cache_bytes=100)
    pack_id, model_id = _seed_real(config, tmp_path, "cool pack", "model.stl", cube_stl)
    conn = library_db.connect(config.config_path)
    library_db.set_model_orientation(conn, model_id, _TURN_X)
    conn.close()
    cached = mesh_cache.cache_path(config.config_path, 99, 1, 2)
    cached.parent.mkdir(parents=True)
    cached.write_bytes(b"x" * 50)

    with TestClient(create_app(config)) as client:
        _login(client)
        r = client.get(f"/packs/{pack_id}/download/{model_id}?upright=1")

    assert r.status_code == 200
    assert "model-upright.stl" in r.headers["content-disposition"]
    assert stl_mesh.Mesh.from_file("m.stl", fh=io.BytesIO(r.content)).vectors.shape == (12, 3, 3)
    assert list(mesh_cache.cache_dir(config.config_path).iterdir()) == [cached]


def test_a_kept_upright_copy_is_sent_when_too_little_memory_is_free(client, config, tmp_path, cube_stl, monkeypatch):
    """As the 3D view's kept mesh: and the view's own mesh being kept
    says nothing of the upright copy, which is another."""
    from omnichest3d.config import Config

    _login(client)
    pack_id, model_id = _seed_real(config, tmp_path, "cool pack", "model.stl", cube_stl)
    conn = library_db.connect(config.config_path)
    library_db.set_model_orientation(conn, model_id, _TURN_X)
    conn.close()
    url = f"/packs/{pack_id}/download/{model_id}?upright=1"
    may_use = 1
    monkeypatch.setattr(Config, "model_limit", lambda self, held_bytes=0: may_use)

    refused = client.get(url)
    may_use = 0
    baked = client.get(url)
    may_use = 1
    kept = client.get(url)

    assert refused.status_code == 413 and "Try again when more memory is free." in refused.text
    assert (baked.status_code, kept.status_code) == (200, 200)
    assert kept.content == baked.content


def test_an_upright_copy_of_a_file_its_reader_cannot_read_names_no_folder(client, config, tmp_path):
    """As the view's: the upright download's 422 must not carry the
    reader's text, the library's path on the server in it."""
    _login(client)
    pack_id, model_id = _seed_real(
        config, tmp_path, "cool pack", "j.glb", lambda path: path.write_bytes(os.urandom(200))
    )
    conn = library_db.connect(config.config_path)
    library_db.set_model_orientation(conn, model_id, _TURN_X)
    conn.close()

    r = client.get(f"/packs/{pack_id}/download/{model_id}?upright=1")

    assert r.status_code == 422
    detail = r.json()["detail"]
    assert detail.startswith("This .glb file could not be read. ")
    assert str(tmp_path) not in detail and "Error" not in detail


def test_download_upright_without_a_saved_turn_is_the_plain_file(client, config, tmp_path, cube_stl):
    """A model with no correction downloads its own bytes even when
    ?upright=1 is asked - nothing to bake."""
    _login(client)
    pack_id, model_id = _seed_real(config, tmp_path, "cool pack", "model.stl", cube_stl)
    on_disk = (tmp_path / "stl_out" / "cool pack" / "model.stl").read_bytes()

    r = client.get(f"/packs/{pack_id}/download/{model_id}?upright=1")

    assert r.status_code == 200
    assert r.content == on_disk
    assert "model.stl" in r.headers["content-disposition"]
    assert "upright" not in r.headers["content-disposition"]


def test_no_upright_copy_of_a_corrupted_model(client, config, tmp_path, cube_stl):
    """A turn saved before the file was found corrupted offered Upright,
    and ?upright=1 handed back a baked copy of its sound part under the
    model's name. Refused in a sentence pointing at the plain Download,
    which stays; neither page offers it."""
    _login(client)
    pack_id, model_id = _seed_real(config, tmp_path, "cool pack", "model.stl", cube_stl)
    on_disk = (tmp_path / "stl_out" / "cool pack" / "model.stl").read_bytes()
    conn = library_db.connect(config.config_path)
    library_db.set_model_orientation(conn, model_id, _TURN_X)
    with conn:
        library_db.record_check(conn, model_id, ("damaged", "40 of its 448 triangles are sound"))
    conn.close()

    r = client.get(f"/packs/{pack_id}/download/{model_id}?upright=1")
    plain = client.get(f"/packs/{pack_id}/download/{model_id}")
    row = client.get(f"/packs/{pack_id}").text
    page = client.get(f"/packs/{pack_id}/models/{model_id}/view").text

    assert r.status_code == 422
    assert r.json()["detail"] == "This file is corrupted, so no upright copy is made. Download the file as it is."
    assert plain.status_code == 200 and plain.content == on_disk
    assert "?upright=1" not in row and "?upright=1" not in page
    assert f'href="/packs/{pack_id}/download/{model_id}"' in row


def test_download_upright_of_a_3mf_is_a_labelled_stl_copy(client, config, tmp_path, cube_3mf):
    """A non-STL served upright becomes a converted binary STL, named
    -upright.stl so the changed type is plain rather than a different
    format handed back under the old name."""
    _login(client)
    pack_id, model_id = _seed_real(config, tmp_path, "cool pack", "model.3mf", cube_3mf)
    conn = library_db.connect(config.config_path)
    library_db.set_model_orientation(conn, model_id, _TURN_X)
    conn.close()

    r = client.get(f"/packs/{pack_id}/download/{model_id}?upright=1")

    assert r.status_code == 200
    assert "model-upright.stl" in r.headers["content-disposition"]
    assert len(r.content) == 84 + 50 * 12  # the cube, converted and baked


def test_download_upright_is_cached_and_revalidates(client, config, tmp_path, cube_stl):
    """The bake is kept: a second request carrying its ETag is a 304, not
    another off-process conversion."""
    _login(client)
    pack_id, model_id = _seed_real(config, tmp_path, "cool pack", "model.stl", cube_stl)
    conn = library_db.connect(config.config_path)
    library_db.set_model_orientation(conn, model_id, _TURN_X)
    conn.close()

    first = client.get(f"/packs/{pack_id}/download/{model_id}?upright=1")
    etag = first.headers["etag"]
    second = client.get(
        f"/packs/{pack_id}/download/{model_id}?upright=1", headers={"If-None-Match": etag}
    )
    assert second.status_code == 304


def test_download_pack_returns_zip_excluding_img(client, config, tmp_path):
    _login(client)
    pack_id = _seed_pack(
        config,
        tmp_path,
        "dragon bundle",
        {
            "model.stl": b"top-level-model",
            "sub/other.stl": b"nested-model",
            "_img_/model.png": b"generated-preview",
        },
    )

    r = client.get(f"/packs/{pack_id}/download")

    assert r.status_code == 200
    assert r.headers["content-type"] == "application/zip"
    with zipfile.ZipFile(io.BytesIO(r.content)) as zf:
        names = sorted(zf.namelist())
        assert names == ["dragon bundle/model.stl", "dragon bundle/sub/other.stl"]
        assert zf.read("dragon bundle/model.stl") == b"top-level-model"
        assert zf.read("dragon bundle/sub/other.stl") == b"nested-model"


def test_download_pack_zip_excludes_an_escaping_symlink(client, config, tmp_path):
    _login(client)
    secret = tmp_path / "secret.txt"
    secret.write_bytes(b"TOP SECRET")
    pack_id = _seed_pack(config, tmp_path, "dragon bundle", {"model.stl": b"real-model"})
    (tmp_path / "stl_out" / "dragon bundle" / "escape.stl").symlink_to(secret)

    r = client.get(f"/packs/{pack_id}/download")

    assert r.status_code == 200
    assert b"TOP SECRET" not in r.content
    with zipfile.ZipFile(io.BytesIO(r.content)) as zf:
        assert zf.namelist() == ["dragon bundle/model.stl"]


def test_download_pack_404_for_unknown_pack(client):
    _login(client)
    r = client.get("/packs/999999/download")
    assert r.status_code == 404


def test_download_folder_returns_only_that_subfolder(client, config, tmp_path):
    _login(client)
    pack_id = _seed_pack(
        config,
        tmp_path,
        "variant pack",
        {
            "variant-a/model.stl": b"a-content",
            "variant-b/model.stl": b"b-content",
        },
    )

    r = client.get(f"/packs/{pack_id}/download-folder", params={"folder": "variant-a"})

    assert r.status_code == 200
    with zipfile.ZipFile(io.BytesIO(r.content)) as zf:
        assert zf.namelist() == ["variant-a/model.stl"]
        assert zf.read("variant-a/model.stl") == b"a-content"


def test_download_folder_404_for_traversal_attempt(client, config, tmp_path):
    _login(client)
    pack_id = _seed_pack(config, tmp_path, "variant pack", {"variant-a/model.stl": b"a"})

    r = client.get(f"/packs/{pack_id}/download-folder", params={"folder": "../../etc"})
    assert r.status_code == 404

    r2 = client.get(f"/packs/{pack_id}/download-folder", params={"folder": "/etc"})
    assert r2.status_code == 404


def test_download_folder_404_for_nonexistent_folder(client, config, tmp_path):
    _login(client)
    pack_id = _seed_pack(config, tmp_path, "variant pack", {"variant-a/model.stl": b"a"})

    r = client.get(f"/packs/{pack_id}/download-folder", params={"folder": "no-such-folder"})
    assert r.status_code == 404


# --- a ZIP of the models ticked on the pack page ---


def _model_ids(config, pack_id) -> dict[str, int]:
    conn = library_db.connect(config.config_path)
    try:
        return {m["relative_path"]: m["id"] for m in library_db.list_models(conn, pack_id)}
    finally:
        conn.close()


def _zip_name(r) -> str:
    """The download's file name, from either form content_disposition writes."""
    header = r.headers["content-disposition"]
    if "filename*=utf-8''" in header:
        return unquote(header.split("filename*=utf-8''", 1)[1])
    return header.split('filename="', 1)[1].rstrip('"')


def _refusal(r, pack_id) -> str:
    """Where a refused selection is sent, and the sentence it carries."""
    assert r.status_code == 303
    assert r.headers["location"] == f"/packs/{pack_id}"
    return said_by(r)["error"]


def test_download_selected_zips_the_ticked_models_where_they_sit_in_the_pack(client, config, tmp_path):
    _login(client)
    pack_id = _seed_pack(
        config,
        tmp_path,
        "variant pack",
        {
            "variant-a/model.stl": b"a-content",
            "variant-b/model.stl": b"b-content",
            "base.stl": b"base-content",
        },
    )
    ids = _model_ids(config, pack_id)

    r = client.get(
        f"/packs/{pack_id}/download-selected",
        params={"ids": [ids["variant-b/model.stl"], ids["variant-a/model.stl"]]},
    )

    assert r.status_code == 200
    assert r.headers["content-type"] == "application/zip"
    assert _zip_name(r) == "variant pack - 2 selected.zip"
    with zipfile.ZipFile(io.BytesIO(r.content)) as zf:
        # Two files called model.stl, kept apart by the folders they sit
        # in - and in path order, not the order they were ticked.
        assert zf.namelist() == ["variant pack/variant-a/model.stl", "variant pack/variant-b/model.stl"]
        assert zf.read("variant pack/variant-a/model.stl") == b"a-content"
        assert zf.read("variant pack/variant-b/model.stl") == b"b-content"


def test_download_selected_zips_a_model_ticked_twice_once(client, config, tmp_path):
    _login(client)
    pack_id = _seed_pack(config, tmp_path, "cool pack", {"model.stl": b"x", "other.stl": b"y"})
    model_id = _model_ids(config, pack_id)["model.stl"]

    r = client.get(f"/packs/{pack_id}/download-selected", params={"ids": [model_id, model_id]})

    with zipfile.ZipFile(io.BytesIO(r.content)) as zf:
        assert zf.namelist() == ["cool pack/model.stl"]
    assert _zip_name(r) == "cool pack - 1 selected.zip"


def test_download_selected_leaves_out_ids_that_are_not_this_packs_models(client, config, tmp_path):
    """A tick outlives the model it named, and an id can be typed into the
    URL: what is not a model of THIS pack is left out, never zipped, and
    the file name counts only what went in."""
    _login(client)
    pack_id = _seed_pack(config, tmp_path, "cool pack", {"model.stl": b"mine"})
    other_id = _seed_pack(config, tmp_path, "other pack", {"secret.stl": b"not yours"})
    mine = _model_ids(config, pack_id)["model.stl"]
    theirs = _model_ids(config, other_id)["secret.stl"]

    r = client.get(f"/packs/{pack_id}/download-selected", params={"ids": [mine, theirs, 999999]})

    assert r.status_code == 200
    assert b"not yours" not in r.content
    with zipfile.ZipFile(io.BytesIO(r.content)) as zf:
        assert zf.namelist() == ["cool pack/model.stl"]
    assert _zip_name(r) == "cool pack - 1 selected.zip"

    alone = client.get(f"/packs/{pack_id}/download-selected", params={"ids": [theirs]}, follow_redirects=False)
    assert _refusal(alone, pack_id) == "None of the selected models is in this pack anymore."


def test_download_selected_with_nothing_ticked_says_so_on_the_pack_page(client, config, tmp_path):
    _login(client)
    pack_id = _seed_pack(config, tmp_path, "cool pack", {"model.stl": b"x"})

    r = client.get(f"/packs/{pack_id}/download-selected", follow_redirects=False)
    assert _refusal(r, pack_id) == "Select the models to download first."

    page = client.get(r.headers["location"])
    assert '<p class="error">Select the models to download first.</p>' in page.text


def test_download_selected_refuses_more_than_the_cap(client, config, tmp_path, monkeypatch):
    from omnichest3d.webui import model_selection

    monkeypatch.setattr(model_selection, "MAX_ZIP", 2)
    _login(client)
    pack_id = _seed_pack(config, tmp_path, "cool pack", {"a.stl": b"a", "b.stl": b"b", "c.stl": b"c"})
    ids = list(_model_ids(config, pack_id).values())

    r = client.get(f"/packs/{pack_id}/download-selected", params={"ids": ids}, follow_redirects=False)

    assert _refusal(r, pack_id) == (
        "A ZIP of selected models holds up to 2, and 3 are selected. "
        "Deselect some, or download the pack or a folder instead."
    )
    # At the cap is fine.
    assert client.get(f"/packs/{pack_id}/download-selected", params={"ids": ids[:2]}).status_code == 200


def test_download_selected_does_not_look_up_an_absurd_number_of_ids(client, config, tmp_path, monkeypatch):
    from omnichest3d.webui import model_selection

    monkeypatch.setattr(model_selection, "MAX_IDS", 3)
    looked_up = []
    monkeypatch.setattr(
        library_db, "list_pack_models_by_id", lambda *args: looked_up.append(args) or []
    )
    _login(client)
    pack_id = _seed_pack(config, tmp_path, "cool pack", {"a.stl": b"a"})

    r = client.get(f"/packs/{pack_id}/download-selected", params={"ids": [1, 2, 3, 4]}, follow_redirects=False)

    assert "4 are selected" in _refusal(r, pack_id)
    assert looked_up == []


def test_download_selected_leaves_out_a_link_out_of_the_pack(client, config, tmp_path):
    _login(client)
    secret = tmp_path / "secret.txt"
    secret.write_bytes(b"TOP SECRET")
    pack_id = _seed_pack(config, tmp_path, "cool pack", {"model.stl": b"real", "escape.stl": b"placeholder"})
    planted = tmp_path / "stl_out" / "cool pack" / "escape.stl"
    planted.unlink()
    planted.symlink_to(secret)
    ids = _model_ids(config, pack_id)

    r = client.get(f"/packs/{pack_id}/download-selected", params={"ids": list(ids.values())})

    assert b"TOP SECRET" not in r.content
    with zipfile.ZipFile(io.BytesIO(r.content)) as zf:
        assert zf.namelist() == ["cool pack/model.stl"]

    alone = client.get(
        f"/packs/{pack_id}/download-selected", params={"ids": [ids["escape.stl"]]}, follow_redirects=False
    )
    assert _refusal(alone, pack_id) == "None of the selected models' files can be read on the server."


def test_download_selected_leaves_out_a_file_gone_from_disk(client, config, tmp_path):
    _login(client)
    pack_id = _seed_pack(config, tmp_path, "cool pack", {"model.stl": b"here", "gone.stl": b"was here"})
    (tmp_path / "stl_out" / "cool pack" / "gone.stl").unlink()
    ids = _model_ids(config, pack_id)

    r = client.get(f"/packs/{pack_id}/download-selected", params={"ids": list(ids.values())})

    with zipfile.ZipFile(io.BytesIO(r.content)) as zf:
        assert zf.namelist() == ["cool pack/model.stl"]
    assert _zip_name(r) == "cool pack - 1 selected.zip"


def test_download_selected_leaves_out_a_file_the_server_cannot_read(client, config, tmp_path, monkeypatch):
    """Refused rather than missing - the share's permissions
    (architecture.md, "Library permissions"). Faked, because this suite
    runs as root, which reads a mode-000 file anyway."""
    from omnichest3d import access_problems

    real = access_problems.open_error

    def refused(path):
        if Path(path).name == "locked.stl":
            return PermissionError(errno.EACCES, "Permission denied", os.fspath(path))
        return real(path)

    monkeypatch.setattr(access_problems, "open_error", refused)
    _login(client)
    pack_id = _seed_pack(config, tmp_path, "cool pack", {"model.stl": b"here", "locked.stl": b"no"})
    ids = list(_model_ids(config, pack_id).values())

    r = client.get(f"/packs/{pack_id}/download-selected", params={"ids": ids})

    with zipfile.ZipFile(io.BytesIO(r.content)) as zf:
        assert zf.namelist() == ["cool pack/model.stl"]
    assert _zip_name(r) == "cool pack - 1 selected.zip"


def test_download_selected_404_for_unknown_pack(client):
    _login(client)
    assert client.get("/packs/999999/download-selected", params={"ids": [1]}).status_code == 404


def test_pack_detail_lists_folders_for_nested_pack(client, config, tmp_path):
    _login(client)
    pack_id = _seed_pack(
        config,
        tmp_path,
        "variant pack",
        {
            "variant-a/model.stl": b"a",
            "variant-b/model.stl": b"b",
        },
    )

    r = client.get(f"/packs/{pack_id}")

    assert "variant-a" in r.text
    assert "variant-b" in r.text
    assert f"/packs/{pack_id}/download-folder?folder=variant-a" in r.text


def test_pack_detail_has_no_folder_list_for_flat_pack(client, config, tmp_path):
    _login(client)
    pack_id = _seed_pack(config, tmp_path, "flat pack", {"model.stl": b"x"})

    r = client.get(f"/packs/{pack_id}")

    assert "download-folder" not in r.text


# --- an abandoned download ---


def _worker_threads():
    return {t for t in threading.enumerate() if "worker" in t.name}


def _big_pack(tmp_path, files=6, size=3_000_000):
    """Big enough that the producer fills the 8-chunk queue while the
    consumer is not reading - which is the whole condition. A pack that
    fits inside the queue never reproduced the leak, which is why it went
    unnoticed for so long."""
    pack = tmp_path / "big pack"
    pack.mkdir(parents=True)
    for i in range(files):
        (pack / f"model{i}.stl").write_bytes(os.urandom(size))
    return downloads.iter_pack_files(pack, "big pack")


def test_abandoning_a_download_leaves_no_thread_behind(tmp_path):
    """The leak: `write` checked the stop event BEFORE a blocking `put`,
    so once the queue filled the worker parked inside `put` where nothing
    could reach it - the generator's `finally` sets the event, but only a
    consumer taking a chunk would wake the thread, and the consumer is
    what has just gone away.

    Measured before the fix: one live `Thread-N (worker)` and one open
    descriptor on the pack's first file, per abandoned download, for the
    life of the process.
    """
    files = _big_pack(tmp_path)
    before = _worker_threads()

    stream = downloads.stream_zip(files)
    next(stream)
    time.sleep(0.5)  # let the producer fill the queue and block
    stream.close()

    assert _worker_threads() - before == set()


def test_abandoning_a_download_closes_the_file_it_was_reading(tmp_path):
    """The half the item did not name. The leaked thread was inside
    `zf.write(path, ...)`, so it also held that pack file open - on a
    library served off a network mount, indefinitely."""
    files = _big_pack(tmp_path)
    pack_dir = str(tmp_path / "big pack")

    def open_pack_files():
        held = []
        for fd in os.listdir("/proc/self/fd"):
            try:
                target = os.readlink(f"/proc/self/fd/{fd}")
            except OSError:
                continue
            if target.startswith(pack_dir):
                held.append(target)
        return held

    stream = downloads.stream_zip(files)
    next(stream)
    time.sleep(0.5)
    stream.close()

    assert open_pack_files() == []


def test_abandoning_a_download_before_the_queue_fills_still_works(tmp_path):
    """The case that always worked, kept as a test so the fix is not
    mistaken for the thing that made it work."""
    files = _big_pack(tmp_path, files=1, size=1000)
    before = _worker_threads()

    stream = downloads.stream_zip(files)
    next(stream)
    stream.close()

    assert _worker_threads() - before == set()


def test_a_download_nobody_interrupts_still_produces_the_whole_zip(tmp_path):
    """The guard on the fix itself: a producer that now gives up when the
    stop event is set must not give up on a consumer that is merely
    slow.

    Slow means longer than the producer's poll, with the queue full, so
    its put times out and has to try again. This used to sleep 20 ms
    after every chunk instead - under the 100 ms poll, so no put ever
    timed out, and a producer that gave up on the first timeout passed it
    (checked by making it do exactly that). It also took eight seconds,
    the longest of any unit test."""
    files = _big_pack(tmp_path, files=3, size=1_000_000)

    chunks = []
    for index, chunk in enumerate(downloads.stream_zip(files)):
        chunks.append(chunk)
        if index in (1, 100):
            # Once as soon as the queue can have filled, and once mid-file.
            time.sleep(downloads._ABORT_POLL_SECONDS * 3)

    with zipfile.ZipFile(io.BytesIO(b"".join(chunks))) as zf:
        assert sorted(zf.namelist()) == [f"big pack/model{i}.stl" for i in range(3)]
        assert zf.testzip() is None


def test_the_zip_is_stored_not_deflated(tmp_path):
    """Deflate does not make the download smaller so much as slower: over
    ten real packs it produced 67% of the raw bytes at 39 MB/s, against a
    ~118 MB/s LAN, so the stream is capped well below the wire.

    Asserted on the archive's own metadata rather than on its size,
    because a size comparison would pass just as well on incompressible
    test data.
    """
    pack = tmp_path / "pack"
    pack.mkdir()
    (pack / "model.stl").write_bytes(b"solid " * 5000)  # very compressible

    data = b"".join(downloads.stream_zip(downloads.iter_pack_files(pack, "pack")))

    with zipfile.ZipFile(io.BytesIO(data)) as zf:
        info = zf.getinfo("pack/model.stl")
        assert info.compress_type == zipfile.ZIP_STORED
        assert info.compress_size == info.file_size
        assert zf.read("pack/model.stl") == b"solid " * 5000


def test_a_completed_download_logs_no_error(tmp_path, caplog):
    """It is about EVERY download rather than only the abandoned ones.

    `_QueueWriter` has no `tell`, so zipfile wraps it in its own
    `_Tellable` shim - whose `flush` forwards to ours, and the last
    statement of `ZipFile._write_end_record` is exactly that flush. Every
    complete, successful download therefore ended by raising
    `AttributeError: ... no attribute 'flush'` out of `ZipFile.close()`
    into the worker's catch-all.

    Nothing was ever lost - the flush is the last line, after the whole
    archive is queued. What was lost is the log line's meaning: the one
    message that says a download really failed would have cried wolf on
    every download that had not. It has never actually been seen in the
    wild, and that is not luck - the live server's log has no `/download`
    request in it at all, so the feature has simply never been used
    against it. This is the test that means it cannot start.
    """
    pack = tmp_path / "pack"
    pack.mkdir()
    for i in range(3):
        (pack / f"m{i}.stl").write_bytes(b"solid " * 2000)

    with caplog.at_level(logging.ERROR, logger="omnichest3d.webui.downloads"):
        data = b"".join(downloads.stream_zip(downloads.iter_pack_files(pack, "pack")))

    assert caplog.records == []
    with zipfile.ZipFile(io.BytesIO(data)) as zf:
        assert zf.testzip() is None
        assert len(zf.namelist()) == 3


# --- a file that fails while its entry is being written


def _three_files(tmp_path):
    """a.stl, b.stl, c.stl, each 200 KB of its own letter, so what reached
    the wire can be told apart by its bytes."""
    pack = tmp_path / "pack"
    pack.mkdir()
    files = []
    for name in ("a", "b", "c"):
        path = pack / f"{name}.stl"
        path.write_bytes(name.upper().encode() * 200_000)
        files.append((path, f"pack/{name}.stl"))
    return files


def _reading_fails_part_way(monkeypatch, name: str, after: int) -> None:
    """zipfile's own read of the file called `name` fails with EIO after
    `after` bytes, as a read over NFS can: the file opened, and its entry
    had begun, before it failed."""
    real_open = open

    class Failing:
        def __init__(self, handle):
            self._handle, self._left = handle, after

        def read(self, size=-1):
            if self._left <= 0:
                raise OSError(errno.EIO, os.strerror(errno.EIO))
            chunk = self._handle.read(min(size if size > 0 else self._left, self._left))
            self._left -= len(chunk)
            return chunk

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            self._handle.close()

    def failing_open(path, mode="r", *args, **kwargs):
        handle = real_open(path, mode, *args, **kwargs)
        return Failing(handle) if Path(path).name == name else handle

    # zipfile reads a file it is given through the `open` it looks up in
    # its own module, which is the one place to reach without a share
    # that really fails.
    monkeypatch.setattr(zipfile, "open", failing_open, raising=False)


def _drain(stream) -> tuple[bytes, Exception | None]:
    sent = []
    try:
        for chunk in stream:
            sent.append(chunk)
    except downloads.ZipCutOff as exc:
        return b"".join(sent), exc
    return b"".join(sent), None


def test_a_file_failing_part_way_fails_the_zip_download(tmp_path, monkeypatch, caplog):
    """The download used to end as a finished one: closing the archive on
    the way out recorded b.stl with the 50,000 bytes it had got, under
    their own CRC, and wrote the central directory. The zip opened and
    `testzip()` found nothing wrong, with b.stl cut short and c.stl
    missing. Now the stream raises, so the server closes the connection
    without its last chunk and the browser shows the download failed -
    and what was sent is not a zip anything would open as whole."""
    files = _three_files(tmp_path)
    _reading_fails_part_way(monkeypatch, "b.stl", after=50_000)
    before = _worker_threads()

    with caplog.at_level(logging.WARNING, logger="omnichest3d.webui.downloads"):
        sent, cut_off = _drain(downloads.stream_zip(files))

    assert cut_off is not None and "b.stl" in str(cut_off)
    with pytest.raises(zipfile.BadZipFile):
        zipfile.ZipFile(io.BytesIO(sent))
    assert b"A" * 200_000 in sent  # what went before it went whole
    assert b"C" * 1_000 not in sent  # and nothing after it went at all
    assert [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING] == [
        f"cut a zip download off part-way through {files[1][0]}: input/output error (file, mode 0644, owner "
        f"{os.getuid()}:{os.getgid()})"
    ]
    assert _worker_threads() - before == set()


def test_a_file_gone_at_its_turn_is_left_out_of_the_zip(tmp_path, monkeypatch, caplog):
    """Gone between the look that leaves out a file the server cannot open
    and zipfile's own open of it: nothing of its entry has been written,
    because zipfile stats and opens the file before it writes the header.
    So it is left out like the file the look catches, and the rest go in.
    It used to end the archive there, c.stl missing as well."""
    from omnichest3d import access_problems

    files = _three_files(tmp_path)
    gone = files[1][0]
    real = access_problems.open_error
    monkeypatch.setattr(access_problems, "open_error", lambda path: None if path == gone else real(path))
    gone.unlink()

    with caplog.at_level(logging.WARNING):
        sent, cut_off = _drain(downloads.stream_zip(files))

    assert cut_off is None
    with zipfile.ZipFile(io.BytesIO(sent)) as zf:
        assert zf.testzip() is None
        assert zf.namelist() == ["pack/a.stl", "pack/c.stl"]
        assert zf.read("pack/c.stl") == b"C" * 200_000
    assert [r.getMessage() for r in caplog.records] == [f"cannot read {gone}: no such file or directory"]


def test_a_pack_download_that_fails_part_way_does_not_end_as_a_finished_one(client, config, tmp_path, monkeypatch):
    """Through the route, which hands the generator to the response as it
    is: the error reaches the server, which is what cuts the connection
    (a test client raises it instead)."""
    _login(client)
    pack_id = _seed_pack(
        config, tmp_path, "dragon bundle", {"a.stl": b"A" * 100_000, "b.stl": b"B" * 100_000}
    )
    _reading_fails_part_way(monkeypatch, "a.stl", after=10_000)

    with pytest.raises(downloads.ZipCutOff, match="a.stl"):
        client.get(f"/packs/{pack_id}/download")


def test_a_file_dated_before_1980_goes_in_dated_1980(tmp_path):
    """A zip cannot hold a date before 1980, and zipfile raises for one
    unless told to clamp it. Such a file must not end its pack's zip
    where it comes: it goes in dated 1980-01-01."""
    files = _three_files(tmp_path)
    old = files[1][0]
    stamp = time.mktime((1975, 6, 1, 12, 0, 0, 0, 0, -1))
    os.utime(old, (stamp, stamp))

    sent, cut_off = _drain(downloads.stream_zip(files))

    assert cut_off is None
    with zipfile.ZipFile(io.BytesIO(sent)) as zf:
        assert zf.testzip() is None
        assert zf.namelist() == ["pack/a.stl", "pack/b.stl", "pack/c.stl"]
        assert zf.getinfo("pack/b.stl").date_time == (1980, 1, 1, 0, 0, 0)
