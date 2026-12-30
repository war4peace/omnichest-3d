"""The 3D viewer's routes and its marks on the pack page and model rows.
The drawing itself is a browser test (tests/browser/); these cover what the
server sends."""

from __future__ import annotations

import io
import os
import re

import pytest
from fastapi.testclient import TestClient
from stl import mesh as stl_mesh

from omnichest3d import library_db, library_folders
from omnichest3d.config import Config
from omnichest3d.execution.pack_scan import scan_pack
from omnichest3d.execution.run_state import UnitRecord
from omnichest3d.rendering import cad_mesh
from omnichest3d.webui import mesh_cache, mesh_export
from omnichest3d.webui.app import create_app
from tests.unit.cad_files import Box, step_file


def _config(tmp_path, **overrides) -> Config:
    base = {
        "stl_dl_path": tmp_path / "stl_dl",
        "stl_tmp_path": tmp_path / "stl_tmp",
        "stl_out_path": tmp_path / "stl_out",
        "config_path": tmp_path / "config",
        "log_level": "INFO",
        "free_space_floor_gb": 50.0,
        "free_space_safety_margin": 1.15,
    }
    return Config(**{**base, **overrides})


@pytest.fixture
def config(tmp_path):
    return _config(tmp_path)


def _client(config):
    return TestClient(create_app(config))


def _csrf(html: str) -> str:
    return re.search(r'name="csrf_token" value="([^"]+)"', html).group(1)


def _login(client):
    r = client.get("/setup")
    client.post(
        "/setup",
        data={"display_name": "owner", "password": "testpass123",
              "confirm_password": "testpass123", "csrf_token": _csrf(r.text)},
        follow_redirects=False,
    )


def _seed(config, tmp_path, cube_stl, *, name="cool pack", model="model.stl", ascii=False, extra=None):
    """A pack with one real cube on disk and a thumbnail row, so the pack
    page previews it."""
    conn = library_db.connect(config.config_path)
    library_db.initialize_schema(conn)
    library_folders.sync(conn, config)  # as the server's startup does
    dest = tmp_path / "stl_out" / name
    dest.mkdir(parents=True)
    cube_stl(dest / model, ascii=ascii)
    if extra:
        for filename, writer in extra.items():
            writer(dest / filename)
    record = UnitRecord(
        unit_id=f"unit-{name}", display_name=name, kind="single_archive",
        sources=["/stl_dl/x.zip"], destination_path=str(dest), outcome="extracted",
        marketing_strings_db_version=1,
    )
    pack_id = library_db.record_accepted_unit(conn, "run-1", record, scan_pack(dest))
    model_id = next(m["id"] for m in library_db.list_models(conn, pack_id) if m["relative_path"] == model)
    library_db.record_thumbnail(conn, model_id, b"\x89PNG\r\n\x1a\nfake")
    conn.close()
    return pack_id, model_id


def _seed_3mf(config, tmp_path, cube_3mf, *, name="cool pack", model="model.3mf"):
    """A pack with one real cube-in-a-3MF, so the mesh route has to
    convert rather than pass a file through."""
    conn = library_db.connect(config.config_path)
    library_db.initialize_schema(conn)
    library_folders.sync(conn, config)  # as the server's startup does
    dest = tmp_path / "stl_out" / name
    dest.mkdir(parents=True)
    cube_3mf(dest / model)
    record = UnitRecord(
        unit_id=f"unit-{name}", display_name=name, kind="single_archive",
        sources=["/stl_dl/x.zip"], destination_path=str(dest), outcome="extracted",
        marketing_strings_db_version=1,
    )
    pack_id = library_db.record_accepted_unit(conn, "run-1", record, scan_pack(dest))
    model_id = next(m["id"] for m in library_db.list_models(conn, pack_id) if m["relative_path"] == model)
    library_db.record_thumbnail(conn, model_id, b"\x89PNG\r\n\x1a\nfake")
    conn.close()
    return pack_id, model_id


def _seed_step(config, tmp_path, *boxes):
    return _seed_3mf(config, tmp_path, lambda path: path.write_bytes(step_file(*boxes)), model="part.step")


# --- the view page ---


def test_the_view_page_renders_with_the_nav_and_the_importmap(config, tmp_path, cube_stl):
    pack_id, model_id = _seed(config, tmp_path, cube_stl)
    client = _client(config)
    _login(client)

    r = client.get(f"/packs/{pack_id}/models/{model_id}/view")

    assert r.status_code == 200
    assert "Logged in as" in r.text  # nav present -> user was passed
    assert 'type="importmap"' in r.text
    assert "/static/three/three.module.js" in r.text
    assert f'data-viewer-load="/packs/{pack_id}/models/{model_id}/mesh.stl"' in r.text


def test_the_view_page_404s_for_a_model_in_another_pack(config, tmp_path, cube_stl):
    pack_a, _ = _seed(config, tmp_path, cube_stl, name="a")
    _, model_b = _seed(config, tmp_path, cube_stl, name="b")
    client = _client(config)
    _login(client)

    assert client.get(f"/packs/{pack_a}/models/{model_b}/view").status_code == 404


def test_the_view_page_explains_a_model_over_the_limit(tmp_path, cube_stl):
    config = _config(tmp_path, viewer_max_model_bytes=100)
    pack_id, model_id = _seed(config, tmp_path, cube_stl)
    client = _client(config)
    _login(client)

    r = client.get(f"/packs/{pack_id}/models/{model_id}/view")

    assert r.status_code == 200
    assert "viewer limit" in r.text
    assert "data-viewer-start" not in r.text  # no load button for a refused model


# --- the mesh route ---


def test_a_binary_stl_is_served_unchanged(config, tmp_path, cube_stl):
    pack_id, model_id = _seed(config, tmp_path, cube_stl)
    on_disk = (tmp_path / "stl_out" / "cool pack" / "model.stl").read_bytes()
    client = _client(config)
    _login(client)

    r = client.get(f"/packs/{pack_id}/models/{model_id}/mesh.stl")

    assert r.status_code == 200
    assert r.content == on_disk
    assert r.headers["content-type"] == "model/stl"
    assert r.headers["accept-ranges"] == "bytes"
    assert r.headers["etag"]
    assert r.headers["cache-control"] == "private, no-cache"


def _rewritten(path, write) -> None:
    """`path` written again, a second later by its time, as a file
    replaced on the share is."""
    before = path.stat().st_mtime_ns
    write(path)
    os.utime(path, ns=(before + 1_000_000_000, before + 1_000_000_000))


def test_a_binary_stl_replaced_on_disk_is_sent_anew_and_one_unchanged_answers_304(config, tmp_path, cube_stl):
    """The mesh was kept for a week, so a browser that had opened a
    model showed its old mesh after the file was replaced, while the
    thumbnail beside it showed the new one. Now the browser asks at
    every open."""
    pack_id, model_id = _seed(config, tmp_path, cube_stl)
    client = _client(config)
    _login(client)
    url = f"/packs/{pack_id}/models/{model_id}/mesh.stl"
    first = client.get(url)

    again = client.get(url, headers={"If-None-Match": first.headers["etag"]})
    assert again.status_code == 304 and again.content == b""
    assert again.headers["cache-control"] == "private, no-cache"
    assert again.headers["etag"] == first.headers["etag"]

    on_disk = tmp_path / "stl_out" / "cool pack" / "model.stl"
    _rewritten(on_disk, lambda path: cube_stl(path, scale=2.0))
    after = client.get(url, headers={"If-None-Match": first.headers["etag"]})
    assert after.status_code == 200
    assert after.content == on_disk.read_bytes() != first.content
    assert after.headers["etag"] != first.headers["etag"]


def test_a_converted_mesh_whose_file_was_replaced_is_converted_and_sent_anew(config, tmp_path, cube_stl):
    pack_id, model_id = _seed(config, tmp_path, cube_stl, ascii=True)
    client = _client(config)
    _login(client)
    url = f"/packs/{pack_id}/models/{model_id}/mesh.stl"
    first = client.get(url)
    assert first.headers["cache-control"] == "private, no-cache"

    again = client.get(url, headers={"If-None-Match": first.headers["etag"]})
    assert again.status_code == 304 and again.headers["cache-control"] == "private, no-cache"

    _rewritten(tmp_path / "stl_out" / "cool pack" / "model.stl", lambda path: cube_stl(path, ascii=True, scale=2.0))
    after = client.get(url, headers={"If-None-Match": first.headers["etag"]})
    assert after.status_code == 200 and after.content != first.content


def test_a_range_request_is_honoured_on_a_binary_stl(config, tmp_path, cube_stl):
    pack_id, model_id = _seed(config, tmp_path, cube_stl)
    client = _client(config)
    _login(client)

    r = client.get(f"/packs/{pack_id}/models/{model_id}/mesh.stl", headers={"Range": "bytes=0-83"})

    assert r.status_code == 206
    assert len(r.content) == 84


def test_an_ascii_stl_is_converted_and_revalidates(config, tmp_path, cube_stl):
    pack_id, model_id = _seed(config, tmp_path, cube_stl, ascii=True)
    client = _client(config)
    _login(client)

    r = client.get(f"/packs/{pack_id}/models/{model_id}/mesh.stl")

    assert r.status_code == 200
    assert len(r.content) == 84 + 50 * 12
    assert stl_mesh.Mesh.from_file("x.stl", fh=io.BytesIO(r.content)).vectors.shape == (12, 3, 3)
    assert r.headers["accept-ranges"] == "bytes"  # converted meshes are served from the cache file
    assert r.headers["etag"].endswith(f'-m{mesh_export.MESH_EXPORT_VERSION}"')

    again = client.get(f"/packs/{pack_id}/models/{model_id}/mesh.stl", headers={"If-None-Match": r.headers["etag"]})
    assert again.status_code == 304


def test_a_mesh_over_the_cache_s_cap_is_sent_and_not_kept(tmp_path, cube_stl):
    """The prune after the build removed every other entry and then the
    mesh, and the answer was a 500."""
    from omnichest3d.webui import mesh_cache

    config = _config(tmp_path, viewer_cache_bytes=100)
    pack_id, model_id = _seed(config, tmp_path, cube_stl, ascii=True)
    cached = mesh_cache.cache_path(config.config_path, 99, 1, 2)
    cached.parent.mkdir(parents=True)
    cached.write_bytes(b"x" * 50)
    client = _client(config)
    _login(client)

    r = client.get(f"/packs/{pack_id}/models/{model_id}/mesh.stl")

    assert r.status_code == 200
    assert len(r.content) == 84 + 50 * 12
    assert list(mesh_cache.cache_dir(config.config_path).iterdir()) == [cached]


def test_a_mesh_over_the_cap_and_the_viewer_limit_is_refused_and_not_kept(tmp_path, cube_3mf, monkeypatch):
    """Refused on its real size after the build, as below, a mesh not
    kept is removed with the refusal."""
    from omnichest3d import config as config_module
    from omnichest3d.webui import mesh_cache

    monkeypatch.setitem(config_module.VIEWER_SIZE_WEIGHTS, "3mf", 0.001)
    config = _config(tmp_path, viewer_large_model_bytes=0, viewer_max_model_bytes=500, viewer_cache_bytes=100)
    pack_id, model_id = _seed_3mf(config, tmp_path, cube_3mf)
    client = _client(config)
    _login(client)

    r = client.get(f"/packs/{pack_id}/models/{model_id}/mesh.stl")

    assert r.status_code == 413 and "converts to" in r.json()["detail"]
    assert list(mesh_cache.cache_dir(config.config_path).iterdir()) == []


def test_over_the_limit_is_413_with_the_size_and_the_limit(tmp_path, cube_stl):
    config = _config(tmp_path, viewer_max_model_bytes=100)
    pack_id, model_id = _seed(config, tmp_path, cube_stl)
    client = _client(config)
    _login(client)

    r = client.get(f"/packs/{pack_id}/models/{model_id}/mesh.stl")

    assert r.status_code == 413
    assert "viewer limit" in r.json()["detail"]


def test_a_file_its_reader_cannot_read_is_said_without_a_folder_or_a_class(config, tmp_path, cube_stl, caplog):
    """A junk .glb read *"ValueError: AssimpError: No suitable reader
    found for the file format of file "/.../j.glb"."*, to any account, a
    viewer included. The whole text goes to the log."""
    import logging

    pack_id, model_id = _seed(
        config, tmp_path, cube_stl, extra={"j.glb": lambda path: path.write_bytes(b"\x93junk\x00" * 40)}
    )
    model_id = next(
        m["id"] for m in library_db.list_models(library_db.connect(config.config_path), pack_id)
        if m["relative_path"] == "j.glb"
    )
    client = _client(config)
    _login(client)

    with caplog.at_level(logging.WARNING, logger="omnichest3d.webui.routes_library"):
        r = client.get(f"/packs/{pack_id}/models/{model_id}/mesh.stl")

    assert r.status_code == 422
    detail = r.json()["detail"]
    assert detail.startswith("This .glb file could not be read. ")
    assert str(tmp_path) not in detail and "Error" not in detail
    logged = [rec.getMessage() for rec in caplog.records if "the 3D view could not read" in rec.getMessage()]
    assert len(logged) == 1 and str(tmp_path / "stl_out" / "cool pack" / "j.glb") in logged[0]
    assert "AssimpError" in logged[0]


def test_an_unreadable_stl_is_422_with_a_reason(config, tmp_path, cube_stl):
    """A file that is not an STL at all - the mesh route reports why
    rather than 500ing."""
    pack_id, model_id = _seed(config, tmp_path, cube_stl, ascii=True)
    (tmp_path / "stl_out" / "cool pack" / "model.stl").write_bytes(b"solid not-really-an-stl\n")
    client = _client(config)
    _login(client)

    r = client.get(f"/packs/{pack_id}/models/{model_id}/mesh.stl")

    assert r.status_code == 422
    assert r.json()["detail"]


def test_a_path_that_escapes_the_pack_folder_is_404(config, tmp_path, cube_stl):
    pack_id, model_id = _seed(config, tmp_path, cube_stl)
    conn = library_db.connect(config.config_path)
    with conn:
        conn.execute("UPDATE models SET relative_path = ? WHERE id = ?", ("../escape.stl", model_id))
    conn.close()
    (tmp_path / "stl_out" / "escape.stl").write_bytes(b"solid secret\n")
    client = _client(config)
    _login(client)

    assert client.get(f"/packs/{pack_id}/models/{model_id}/mesh.stl").status_code == 404


def test_the_mesh_route_needs_a_login(config, tmp_path, cube_stl):
    pack_id, model_id = _seed(config, tmp_path, cube_stl)
    client = _client(config)

    r = client.get(f"/packs/{pack_id}/models/{model_id}/mesh.stl", follow_redirects=False)
    assert r.status_code in (302, 303, 307)


# --- the converted formats ---


def test_a_3mf_is_served_as_converted_binary_stl(config, tmp_path, cube_3mf):
    pack_id, model_id = _seed_3mf(config, tmp_path, cube_3mf)
    client = _client(config)
    _login(client)

    r = client.get(f"/packs/{pack_id}/models/{model_id}/mesh.stl")

    assert r.status_code == 200
    assert r.headers["content-type"] == "model/stl"
    assert len(r.content) == 84 + 50 * 12  # the cube, converted
    assert stl_mesh.Mesh.from_file("x.stl", fh=io.BytesIO(r.content)).vectors.shape == (12, 3, 3)
    assert r.headers["accept-ranges"] == "bytes"  # from the cache file
    assert r.headers["etag"].endswith(f'-m{mesh_export.MESH_EXPORT_VERSION}"')


def test_a_converted_mesh_is_cached_and_revalidates(config, tmp_path, cube_3mf):
    pack_id, model_id = _seed_3mf(config, tmp_path, cube_3mf)
    client = _client(config)
    _login(client)
    url = f"/packs/{pack_id}/models/{model_id}/mesh.stl"

    first = client.get(url)
    # A second request revalidates to 304 rather than converting again.
    again = client.get(url, headers={"If-None-Match": first.headers["etag"]})
    assert again.status_code == 304

    # And the cache holds exactly one built file for this model.
    from omnichest3d.webui import mesh_cache

    built = list(mesh_cache.cache_dir(config.config_path).glob("*-full-m*.stl"))
    assert len(built) == 1


def test_a_kept_conversion_is_sent_when_too_little_memory_is_free(config, tmp_path, cube_3mf, monkeypatch):
    """The memory was asked for before the cache was, so a model
    converted already was refused while other programs held the memory,
    though sending the kept mesh needs none."""
    pack_id, model_id = _seed_3mf(config, tmp_path, cube_3mf)
    client = _client(config)
    _login(client)
    url = f"/packs/{pack_id}/models/{model_id}/mesh.stl"
    may_use = 1  # a byte of binary STL
    monkeypatch.setattr(Config, "model_limit", lambda self, held_bytes=0: may_use)

    refused = client.get(url)
    may_use = 0  # no limit
    converted = client.get(url)
    may_use = 1
    kept = client.get(url)

    assert refused.status_code == 413
    said = refused.json()["detail"]
    assert re.fullmatch(
        r"Converting this \d+\.\d\d GB model needs about \d+\.\d\d GB of memory on the server, more than a "
        r"conversion may use now\. Try again when more memory is free\.",
        said,
    )
    assert (converted.status_code, kept.status_code) == (200, 200)
    assert kept.content == converted.content


def test_the_viewer_weight_decides_the_row_and_the_real_size_decides_the_response(
    tmp_path, cube_3mf, monkeypatch
):
    """The row is offered on the weighted estimate; the response is
    refused on the real converted size. A weight that under-estimates
    lets the row invite a model the backstop then refuses."""
    from omnichest3d import config as config_module

    monkeypatch.setitem(config_module.VIEWER_SIZE_WEIGHTS, "3mf", 0.001)
    # The cube converts to 684 bytes; a 500-byte tab limit refuses it,
    # while the 0.001 weight keeps its row viewable.
    config = _config(tmp_path, viewer_large_model_bytes=0, viewer_max_model_bytes=500)
    pack_id, model_id = _seed_3mf(config, tmp_path, cube_3mf)
    client = _client(config)
    _login(client)

    page = client.get(f"/packs/{pack_id}")
    assert 'class="row-view"' in page.text  # the row offered it

    r = client.get(f"/packs/{pack_id}/models/{model_id}/mesh.stl")
    assert r.status_code == 413
    assert "converts to" in r.json()["detail"]


def _packed(path, unpacked):
    """The .3mf at `path` packed again, its geometry padded with spaces to
    `unpacked` bytes, which pack to almost nothing."""
    import zipfile

    with zipfile.ZipFile(path) as archive:
        parts = {name: archive.read(name) for name in archive.namelist()}
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as archive:
        for name, held in parts.items():
            archive.writestr(name, held.ljust(unpacked) if name.endswith(".model") else held)


@pytest.mark.parametrize(("unpacked", "fits"), [(20_000, True), (60_000, False)])
def test_a_large_3mf_is_refused_by_its_unpacked_size(tmp_path, cube_3mf, unpacked, fits):
    """The file's size times 18 is over the limit in both, and the pack's
    page, which opens no file, offers both. The model's page and the mesh
    route read what the file holds."""
    config = _config(tmp_path, viewer_large_model_bytes=1, viewer_max_model_bytes=15_000)

    def make(path):
        _packed(cube_3mf(path), unpacked)
        assert path.stat().st_size * 18 > 15_000 > path.stat().st_size * 0.65

    pack_id, model_id = _seed_3mf(config, tmp_path, make)
    client = _client(config)
    _login(client)

    assert 'class="row-view"' in client.get(f"/packs/{pack_id}").text
    page = client.get(f"/packs/{pack_id}/models/{model_id}/view").text
    r = client.get(f"/packs/{pack_id}/models/{model_id}/mesh.stl")

    assert ("data-viewer-start" in page) is fits and ("of mesh once unpacked" in page) is not fits
    assert r.status_code == (200 if fits else 413)
    if not fits:
        assert "of mesh once unpacked, over this installation's" in r.json()["detail"]


def test_a_large_3mf_that_cannot_be_opened_is_not_called_too_large(tmp_path, cube_3mf):
    """No unpacked size to be had: the reader says what is wrong with it."""
    config = _config(tmp_path, viewer_max_model_bytes=15_000)
    pack_id, model_id = _seed_3mf(config, tmp_path, lambda path: path.write_bytes(b"no archive at all" * 100))
    client = _client(config)
    _login(client)

    assert client.get(f"/packs/{pack_id}/models/{model_id}/view").status_code == 200
    r = client.get(f"/packs/{pack_id}/models/{model_id}/mesh.stl")

    assert r.status_code == 422 and "viewer limit" not in r.json()["detail"]


def test_a_killed_conversion_worker_is_a_503(config, tmp_path, cube_3mf, monkeypatch):
    pack_id, model_id = _seed_3mf(config, tmp_path, cube_3mf)
    client = _client(config)
    _login(client)

    def killed(*_args, **_kwargs):
        raise mesh_export.MeshConversionKilled("the conversion worker was killed")

    monkeypatch.setattr(client.app.state.mesh_converter, "convert", killed)

    r = client.get(f"/packs/{pack_id}/models/{model_id}/mesh.stl")
    assert r.status_code == 503
    assert "killed" in r.json()["detail"]


# --- the pack page and the rows ---


def test_3d_on_the_pack_page_is_the_rows_not_the_picture(config, tmp_path, cube_stl):
    """The pack page's picture has no View in 3D, no Open full window
    and no first model's name under it: they have nothing to do with the
    cover. Every row keeps its own 3D."""
    pack_id, model_id = _seed(config, tmp_path, cube_stl)
    client = _client(config)
    _login(client)

    r = client.get(f"/packs/{pack_id}")

    assert "data-viewer-load=" not in r.text
    assert "data-viewer-target=" not in r.text
    assert "View in 3D" not in r.text
    assert "Open full window" not in r.text
    # The row's 3D control is a button opening the floating modal, in its
    # own column - not a link to the full-window page.
    assert '<button type="button" class="row-view"' in r.text
    assert f'data-viewer-modal="/packs/{pack_id}/models/{model_id}/mesh.stl"' in r.text
    assert '<th class="view-col">3D</th>' in r.text


def test_the_row_3d_control_is_a_modal_button_not_a_view_link(config, tmp_path, cube_stl):
    """The 3D column sits between the thumbnail and the file name, and its
    button opens the floating preview; the row no longer links to /view,
    and the Download cell no longer carries a 3D link beside it."""
    pack_id, model_id = _seed(config, tmp_path, cube_stl)
    client = _client(config)
    _login(client)

    r = client.get(f"/packs/{pack_id}")

    # The view cell comes before the path (File) cell.
    view_at = r.text.index('class="view-cell"')
    path_at = r.text.index('class="path-cell"')
    assert view_at < path_at, "the 3D column must come before the File column"
    # The row has no /view link (that page is reached only from the hero).
    row = re.search(r'<tr id="model-%d".*?</tr>' % model_id, r.text, re.DOTALL).group(0)
    assert "/view" not in row
    assert "row-view-off" not in row  # a viewable model gets the button
    assert 'data-viewer-modal=' in row


def test_the_pack_page_loads_no_module_until_asked(config, tmp_path, cube_stl):
    pack_id, _ = _seed(config, tmp_path, cube_stl)
    client = _client(config)
    _login(client)

    r = client.get(f"/packs/{pack_id}")

    assert re.search(r"import\('/static/viewer\.js\?v=[0-9a-f]{12}'\)", r.text)
    assert '<script type="module"' not in r.text  # nothing eagerly loads three.js


def test_a_large_model_is_marked_and_an_oversized_one_is_greyed(tmp_path, cube_stl):
    config = _config(tmp_path, viewer_large_model_bytes=1, viewer_max_model_bytes=10)
    pack_id, _ = _seed(config, tmp_path, cube_stl)  # the cube is ~684 bytes, over 10
    client = _client(config)
    _login(client)

    r = client.get(f"/packs/{pack_id}")

    assert 'class="row-view-off"' in r.text
    assert "viewer limit" in r.text


def test_a_row_for_a_format_with_no_mesh_route_has_no_3d_link(config, tmp_path, cube_stl):
    """A .lys model - real in the library - shows Download and nothing
    else, so a pack of them gains no noise."""
    pack_id, _ = _seed(config, tmp_path, cube_stl, extra={"figure.lys": lambda p: p.write_bytes(b"\x00" * 32)})
    client = _client(config)
    _login(client)

    r = client.get(f"/packs/{pack_id}")

    assert re.search(r'figure\.lys.*?</tr>', r.text, re.DOTALL)
    lys_row = re.search(r'<tr[^>]*>(?:(?!</tr>).)*figure\.lys(?:(?!</tr>).)*</tr>', r.text, re.DOTALL).group(0)
    assert "/view" not in lys_row
    assert "row-view" not in lys_row


# --- Per-model orientation correction ------

from omnichest3d import orientation as orientation_module  # noqa: E402
from omnichest3d.webui.auth import hash_password  # noqa: E402

_TURN_X = orientation_module.to_code(orientation_module.TURNS["x"])  # one -/+90 about X


def _become_viewer(client, config):
    conn = library_db.connect(config.config_path)
    if library_db.get_user_by_display_name(conn, "kid") is None:
        user_id = library_db.add_user(conn, "kid", role="viewer")
        library_db.set_user_password_hash(conn, user_id, hash_password("viewerpass123"))
    conn.close()
    client.cookies.delete("omnichest_session")
    r = client.get("/login")
    client.post("/login", data={"display_name": "kid", "password": "viewerpass123",
                                "csrf_token": _csrf(r.text)}, follow_redirects=False)


def _orientation_of(config, model_id):
    conn = library_db.connect(config.config_path)
    try:
        return library_db.get_model(conn, model_id)["orientation"]
    finally:
        conn.close()


def _row(html, model_id):
    return re.search(r'<tr id="model-%d".*?</tr>' % model_id, html, re.DOTALL).group(0)


def test_the_row_offers_orientation_save_only_to_an_admin(config, tmp_path, cube_stl):
    """The 3D button carries the save URL and CSRF token for an admin, so
    the modal shows the Turn/Reset/Save controls; a viewer's button
    carries neither, so the controls never appear for them."""
    pack_id, model_id = _seed(config, tmp_path, cube_stl)
    client = _client(config)
    _login(client)

    admin_row = _row(client.get(f"/packs/{pack_id}").text, model_id)
    assert "data-viewer-save=" in admin_row
    assert "data-viewer-csrf=" in admin_row
    # And the orientation attribute is there for everyone (empty = none).
    assert 'data-viewer-orientation=""' in admin_row

    _become_viewer(client, config)
    viewer_row = _row(client.get(f"/packs/{pack_id}").text, model_id)
    assert "data-viewer-save=" not in viewer_row
    assert "data-viewer-csrf=" not in viewer_row
    assert "data-viewer-orientation=" in viewer_row  # still applied, just not editable


def test_a_saved_orientation_reaches_the_row_and_the_view_page(config, tmp_path, cube_stl):
    pack_id, model_id = _seed(config, tmp_path, cube_stl)
    conn = library_db.connect(config.config_path)
    library_db.set_model_orientation(conn, model_id, _TURN_X)
    conn.close()
    client = _client(config)
    _login(client)

    assert f'data-viewer-orientation="{_TURN_X}"' in _row(client.get(f"/packs/{pack_id}").text, model_id)
    view = client.get(f"/packs/{pack_id}/models/{model_id}/view")
    assert f'data-viewer-orientation="{_TURN_X}"' in view.text


def test_a_non_admin_cannot_save_an_orientation(config, tmp_path, cube_stl):
    pack_id, model_id = _seed(config, tmp_path, cube_stl)
    client = _client(config)
    _login(client)
    csrf = _csrf(client.get(f"/packs/{pack_id}").text)
    _become_viewer(client, config)

    r = client.post(
        f"/packs/{pack_id}/models/{model_id}/orientation",
        data={"orientation": _TURN_X, "csrf_token": csrf},
        follow_redirects=False,
    )
    assert r.status_code == 403
    assert _orientation_of(config, model_id) is None  # nothing was written


def test_saving_an_orientation_needs_a_csrf_token(config, tmp_path, cube_stl):
    pack_id, model_id = _seed(config, tmp_path, cube_stl)
    client = _client(config)
    _login(client)

    r = client.post(
        f"/packs/{pack_id}/models/{model_id}/orientation",
        data={"orientation": _TURN_X, "csrf_token": "wrong"},
        follow_redirects=False,
    )
    assert r.status_code == 403
    assert _orientation_of(config, model_id) is None


def test_a_reflection_or_garbage_orientation_is_refused(config, tmp_path, cube_stl):
    pack_id, model_id = _seed(config, tmp_path, cube_stl)
    client = _client(config)
    _login(client)
    csrf = _csrf(client.get(f"/packs/{pack_id}").text)

    for bad in ("-1,0,0,0,1,0,0,0,1", "9,9,9", "not,a,matrix,at,all,x,y,z,w"):
        r = client.post(
            f"/packs/{pack_id}/models/{model_id}/orientation",
            data={"orientation": bad, "csrf_token": csrf},
            follow_redirects=False,
        )
        assert r.status_code == 400, bad
    assert _orientation_of(config, model_id) is None


def test_saving_the_identity_stores_null(config, tmp_path, cube_stl):
    pack_id, model_id = _seed(config, tmp_path, cube_stl)
    conn = library_db.connect(config.config_path)
    library_db.set_model_orientation(conn, model_id, _TURN_X)  # start turned
    conn.close()
    client = _client(config)
    _login(client)
    csrf = _csrf(client.get(f"/packs/{pack_id}").text)

    # The identity code, posted, clears the correction back to NULL.
    try:
        r = client.post(
            f"/packs/{pack_id}/models/{model_id}/orientation",
            data={"orientation": "1,0,0,0,1,0,0,0,1", "csrf_token": csrf},
            follow_redirects=False,
        )
        assert r.status_code == 200
        assert _orientation_of(config, model_id) is None
    finally:
        client.app.state.thumbnail_renderer.shutdown()


def test_saving_a_valid_orientation_persists_and_re_renders(config, tmp_path, cube_stl):
    """A save stores the code, and the same request re-renders that one
    model - deleting the old thumbnail BLOB, recording a new one (a
    fresh generated_at), and rewriting the _img_ preview - then returns
    the refreshed row."""
    pack_id, model_id = _seed(config, tmp_path, cube_stl)
    conn = library_db.connect(config.config_path)
    before = library_db.get_thumbnail_generated_at(conn, model_id)
    conn.close()

    client = _client(config)
    _login(client)
    csrf = _csrf(client.get(f"/packs/{pack_id}").text)
    try:
        r = client.post(
            f"/packs/{pack_id}/models/{model_id}/orientation",
            data={"orientation": _TURN_X, "csrf_token": csrf},
            follow_redirects=False,
        )
        assert r.status_code == 200
        assert f'id="model-{model_id}"' in r.text  # the refreshed row, for the swap

        assert _orientation_of(config, model_id) == _TURN_X

        conn = library_db.connect(config.config_path)
        after = library_db.get_thumbnail_generated_at(conn, model_id)
        data = library_db.get_thumbnail_data(conn, model_id)
        conn.close()
        assert after is not None and after != before  # BLOB replaced, new ETag
        assert data != b"\x89PNG\r\n\x1a\nfake"  # the real render, not the seed stub
        # The full-size _img_ preview was rewritten worker-side.
        assert (tmp_path / "stl_out" / "cool pack" / "_img_" / "model.jpg").is_file()
    finally:
        client.app.state.thumbnail_renderer.shutdown()
        client.app.state.mesh_converter.shutdown()


def test_an_orientation_save_keeps_a_preview_the_archive_carried_in(config, tmp_path, cube_stl):
    """The save's re-render writes the `_img_` preview worker-side like
    the backfill does, so it went the same way: an author's picture
    replaced by this tool's render, this time by a deliberate click. The
    card still has to turn, so the BLOB is replaced either way - what is
    left alone is the file on disk.
    """
    from PIL import Image

    pack_id, model_id = _seed(config, tmp_path, cube_stl)
    pack_dir = tmp_path / "stl_out" / "cool pack"
    (pack_dir / "_img_").mkdir()
    preview = pack_dir / "_img_" / "model.jpg"
    Image.new("RGB", (400, 300), (30, 90, 160)).save(preview, format="JPEG", comment=b"THE AUTHOR'S")
    conn = library_db.connect(config.config_path)
    library_db.record_pack_original_images(conn, pack_id, ["_img_/model.jpg"])
    before = library_db.get_thumbnail_generated_at(conn, model_id)
    conn.close()

    client = _client(config)
    _login(client)
    csrf = _csrf(client.get(f"/packs/{pack_id}").text)
    try:
        r = client.post(
            f"/packs/{pack_id}/models/{model_id}/orientation",
            data={"orientation": _TURN_X, "csrf_token": csrf},
            follow_redirects=False,
        )
        assert r.status_code == 200

        with Image.open(preview) as image:
            assert image.info.get("comment") == b"THE AUTHOR'S", "the author's preview was overwritten"
        # The thumbnail still turned, which is the whole point of the save.
        conn = library_db.connect(config.config_path)
        after = library_db.get_thumbnail_generated_at(conn, model_id)
        conn.close()
        assert after is not None and after != before
    finally:
        client.app.state.thumbnail_renderer.shutdown()


# --- a bounded converter queue ------------------------


def test_a_busy_converter_is_a_503_with_retry_after(config, tmp_path, cube_stl):
    """A request waiting for the one conversion slot holds a request
    thread; with no limit, a few large models could take all forty. Past
    its wait it is told to come back, in words viewer.js shows."""
    import threading

    from omnichest3d.webui import mesh_export

    pack_id, model_id = _seed(config, tmp_path, cube_stl, ascii=True)
    client = _client(config)
    _login(client)
    converter = client.app.state.mesh_converter
    converter.slot = mesh_export.ConversionSlot(wait_seconds=0.2)
    holding, release = threading.Event(), threading.Event()

    def someone_else_converting():
        with converter.slot.hold():
            holding.set()
            release.wait(10)

    thread = threading.Thread(target=someone_else_converting)
    thread.start()
    try:
        assert holding.wait(5)
        r = client.get(f"/packs/{pack_id}/models/{model_id}/mesh.stl")
    finally:
        release.set()
        thread.join()

    assert r.status_code == 503
    assert r.headers["retry-after"] == "30"
    assert "another model is being converted" in r.json()["detail"]
    after = client.get(f"/packs/{pack_id}/models/{model_id}/mesh.stl")
    assert after.status_code == 200


def test_two_requests_for_one_model_convert_it_once(config, tmp_path):
    """The second request waits for the slot behind the first, and must
    not convert again when the file it wants has just appeared. The
    cache is looked at again once the slot is held."""
    import os
    import threading
    import time

    from omnichest3d.webui import mesh_cache, mesh_export

    slot = mesh_export.ConversionSlot(wait_seconds=10)
    builds = []

    def build(destination):
        with slot.hold():  # as the real converter does, inside get_or_build's hold
            builds.append(destination)
            time.sleep(0.3)
            destination.write_bytes(b"\0" * 84)
            return 0

    stat_result = os.stat(tmp_path)
    results = []

    def request():
        results.append(mesh_cache.get_or_build(config.config_path, 7, stat_result, 0, build, slot=slot))

    threads = [threading.Thread(target=request) for _ in range(2)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    assert len(builds) == 1
    assert len(results) == 2 and results[0] == results[1] and results[0].exists()


# --- a corrupted model ---


def _damaged_stl(path):
    """`STL_door_Supported.stl`, shaped: a sound cube, then scrambled
    records whose coordinates reach 3.4e38, the file exactly its count."""
    from tests.unit.test_rendering import _scrambled, _sound_cube, _write_records

    vectors, normals = _sound_cube()
    _write_records(path, vectors, normals, _scrambled(400))


def _model_id(config, name):
    conn = library_db.connect(config.config_path)
    try:
        return conn.execute("SELECT id FROM models WHERE relative_path = ?", (name,)).fetchone()[0]
    finally:
        conn.close()


def _check(config, model_id):
    conn = library_db.connect(config.config_path)
    try:
        row = library_db.model_check(conn, model_id)
        return None if row is None else (row["kind"], row["detail"])
    finally:
        conn.close()


NO_VIEW = "This file is corrupted, so it has no 3D view."
NO_PICTURE = "This file is corrupted, so its picture is not shown."


def _row(html, model_id):
    return re.search(r'<tr id="model-%d".*?</tr>' % model_id, html, re.DOTALL).group(0)


def _corrupt(config, model_id, kind="damaged", detail="48 of its 448 triangles are sound"):
    conn = library_db.connect(config.config_path)
    with conn:
        library_db.record_check(conn, model_id, (kind, detail))
    conn.close()


def test_a_damaged_binary_stl_is_judged_on_its_first_view_and_refused(config, tmp_path, cube_stl):
    """Served as it stood, its scrambled records framed the view on a
    speck; converted to its sound part, a model marked corrupted looked
    sound. Judged on its first view, it is refused, and the verdict kept,
    so its row shows the denied icon from then on."""
    pack_id, _ = _seed(config, tmp_path, cube_stl, extra={"door.stl": _damaged_stl})
    model_id = _model_id(config, "door.stl")
    client = _client(config)
    _login(client)
    assert "data-viewer-modal" in _row(client.get(f"/packs/{pack_id}").text, model_id)

    r = client.get(f"/packs/{pack_id}/models/{model_id}/mesh.stl")

    assert r.status_code == 422
    assert r.json()["detail"] == NO_VIEW
    assert _check(config, model_id) == ("damaged", "48 of its 448 triangles are sound")
    row = _row(client.get(f"/packs/{pack_id}").text, model_id)
    assert "data-viewer-modal" not in row
    assert f'title="{NO_VIEW}"' in row


def test_a_sound_binary_stl_is_judged_once_and_still_served_as_it_stands(
    config, tmp_path, cube_stl, monkeypatch
):
    from omnichest3d.rendering import integrity

    pack_id, model_id = _seed(config, tmp_path, cube_stl)
    on_disk = (tmp_path / "stl_out" / "cool pack" / "model.stl").read_bytes()
    client = _client(config)
    _login(client)

    first = client.get(f"/packs/{pack_id}/models/{model_id}/mesh.stl")

    def judged_again(path):
        raise AssertionError("a model with a verdict is not read for one again")

    monkeypatch.setattr(integrity, "judge_unread_stl", judged_again)
    again = client.get(f"/packs/{pack_id}/models/{model_id}/mesh.stl")

    assert first.content == on_disk and again.content == on_disk
    assert _check(config, model_id) == (None, "")


def test_a_verdict_the_backfill_kept_decides_without_reading_the_file(config, tmp_path, cube_stl, monkeypatch):
    from omnichest3d.rendering import integrity

    pack_id, _ = _seed(config, tmp_path, cube_stl, extra={"door.stl": _damaged_stl})
    model_id = _model_id(config, "door.stl")
    _corrupt(config, model_id)
    monkeypatch.setattr(integrity, "judge_unread_stl", lambda path: pytest.fail("judged again"))
    client = _client(config)
    _login(client)

    r = client.get(f"/packs/{pack_id}/models/{model_id}/mesh.stl")

    assert r.status_code == 422
    assert r.json()["detail"] == NO_VIEW


@pytest.mark.parametrize("kind", ["damaged", "cut_short", "empty", "no_model"])
def test_a_converted_format_found_corrupted_is_refused_before_it_is_converted(
    config, tmp_path, cube_3mf, monkeypatch, kind
):
    """A 3MF, OBJ or text STL is converted by the loader that draws the
    thumbnail, which draws a damaged one's sound part. Every kind is
    refused, by a page drawn before the check or an address typed by
    hand, and nothing is converted."""
    from omnichest3d.webui import mesh_cache

    pack_id, model_id = _seed_3mf(config, tmp_path, cube_3mf)
    _corrupt(config, model_id, kind, "")
    monkeypatch.setattr(mesh_cache, "get_or_build", lambda *a, **k: pytest.fail("converted"))
    client = _client(config)
    _login(client)

    r = client.get(f"/packs/{pack_id}/models/{model_id}/mesh.stl")

    assert r.status_code == 422
    assert r.json()["detail"] == NO_VIEW


def test_a_model_found_sound_keeps_its_picture_and_its_3d_view(config, tmp_path, cube_stl):
    """A verdict of NULL is a file found sound, which nothing changes."""
    pack_id, model_id = _seed(config, tmp_path, cube_stl)
    _corrupt(config, model_id, None, "")
    client = _client(config)
    _login(client)

    row = _row(client.get(f"/packs/{pack_id}").text, model_id)

    assert f"/thumbnails/{model_id}" in row
    assert "data-viewer-modal" in row
    assert "denied" not in row
    assert client.get(f"/packs/{pack_id}/models/{model_id}/mesh.stl").status_code == 200


def test_a_corrupted_row_shows_the_denied_icon_for_its_picture_and_its_3d_view(config, tmp_path, cube_stl):
    """A user must not wonder why a model marked as corrupted looks fine
    in the tool. No picture, no hover preview, no large picture to open,
    no 3D button; the badge, its download and its ticking stay."""
    pack_id, model_id = _seed(config, tmp_path, cube_stl)
    _corrupt(config, model_id)
    client = _client(config)
    _login(client)

    row = _row(client.get(f"/packs/{pack_id}").text, model_id)

    assert f"/thumbnails/{model_id}" not in row
    assert "/preview/" not in row
    assert "data-preview" not in row and "data-image-modal" not in row
    assert "data-viewer-modal" not in row and "row-view-off" not in row
    assert f'<span class="denied thumb-denied" role="img" aria-label="{NO_PICTURE}" title="{NO_PICTURE}">' in row
    assert f'<span class="denied view-denied" role="img" aria-label="{NO_VIEW}" title="{NO_VIEW}">' in row
    assert row.count("<svg") == 2
    assert 'class="badge badge-corrupted"' in row
    assert f'href="/packs/{pack_id}/download/{model_id}">Download</a>' in row
    assert 'class="model-select"' in row


def test_a_corrupted_model_with_no_thumbnail_shows_the_icon_too(config, tmp_path, cube_stl):
    """An empty file draws nothing, so its row showed a dash, as a format
    with no renderer does; marked corrupted, it shows the icon."""
    def empty(path):
        path.write_bytes(b"\0" * 80 + (0).to_bytes(4, "little"))

    pack_id, _ = _seed(config, tmp_path, cube_stl, extra={"empty.stl": empty})
    model_id = _model_id(config, "empty.stl")
    _corrupt(config, model_id, "empty", "holds a header and no triangles")
    client = _client(config)
    _login(client)

    row = _row(client.get(f"/packs/{pack_id}").text, model_id)

    assert "no-thumb" not in row
    assert f'title="{NO_PICTURE}"' in row


def test_a_corrupted_model_s_page_shows_the_icon_and_loads_no_viewer(config, tmp_path, cube_stl):
    pack_id, model_id = _seed(config, tmp_path, cube_stl)
    _corrupt(config, model_id)
    client = _client(config)
    _login(client)

    r = client.get(f"/packs/{pack_id}/models/{model_id}/view")

    assert r.status_code == 200
    block = re.search(r'<div class="viewer-denied">.*?</div>', r.text, re.DOTALL).group(0)
    assert '<span class="denied" aria-hidden="true">' in block
    assert f"<p>{NO_VIEW}</p>" in block
    assert "data-viewer-load" not in r.text
    assert "mountViewer" not in r.text
    assert "Load 3D view" not in r.text
    assert f'href="/packs/{pack_id}/download/{model_id}"' in r.text


def test_a_pack_borrows_the_picture_of_its_first_sound_model(config, tmp_path, cube_stl):
    """A pack with no cover borrows the first sound model's picture, on
    its page and its card; with none, it shows no picture, as a pack
    with none drawn."""
    pack_id, first = _seed(config, tmp_path, cube_stl, model="a.stl", extra={"b.stl": cube_stl})
    second = _model_id(config, "b.stl")
    conn = library_db.connect(config.config_path)
    with conn:
        library_db.record_thumbnail(conn, second, b"\x89PNG\r\n\x1a\nfake")
    conn.close()
    _corrupt(config, first)
    client = _client(config)
    _login(client)

    for page in (f"/packs/{pack_id}", "/packs"):
        html = client.get(page).text
        assert f"/packs/{pack_id}/preview/{second}" in html, page
        assert f"/packs/{pack_id}/preview/{first}" not in html, page
        assert f'src="/thumbnails/{first}' not in html, page

    _corrupt(config, second)
    for page in (f"/packs/{pack_id}", "/packs"):
        html = client.get(page).text
        assert f"/packs/{pack_id}/preview/" not in html, page
        assert 'src="/thumbnails/' not in html, page


# --- the first view judges every format the rule knows ---


def _cut_short_stl(path):
    """A binary STL holding 48 records under a header counting 148: the
    download stopped, and the size is not the count's."""
    from tests.unit.test_rendering import _sound_cube

    vectors, normals = _sound_cube()
    _write_records_counting(path, vectors, normals, len(vectors) + 100)


def _write_records_counting(path, vectors, normals, count):
    import numpy as np

    from tests.unit.test_rendering import _RECORD

    records = np.zeros(len(vectors), dtype=_RECORD)
    records["n"], records["v"] = normals, vectors
    path.write_bytes(b"\0" * 80 + count.to_bytes(4, "little") + records.tobytes())


def _header_counting_twelve(path):
    path.write_bytes(b"\0" * 80 + (12).to_bytes(4, "little"))


def _damaged_text_stl(path):
    """Taurus.stl's case: whole facets, then a block of something else
    that broke a facet, then whole facets again."""
    from tests.unit.test_rendering import _facet_text, _sound_cube

    facets = _facet_text(*_sound_cube())
    block = bytes(range(256)) * 11
    path.write_bytes(b"solid thing\r\n" + b"".join(facets[:20]) + facets[20][:60] + block
                     + b"".join(facets[21:]) + b"endsolid thing\r\n")


def _empty_obj(path):
    path.write_bytes(b"# a vertex and no faces\nv 0 0 0\n")


@pytest.mark.parametrize(
    ("name", "writer", "kind"),
    [
        ("cut.stl", _cut_short_stl, "cut_short"),
        ("header.stl", _header_counting_twelve, "cut_short"),
        ("taurus.stl", _damaged_text_stl, "damaged"),
        ("empty.obj", _empty_obj, "empty"),
    ],
)
def test_a_corrupted_file_the_converter_would_draw_is_judged_and_refused_on_its_first_view(
    config, tmp_path, cube_stl, monkeypatch, name, writer, kind
):
    """The first-view judge reaches a cut-short binary STL, and a damaged
    text STL or OBJ, too: none is converted to its sound part and shown,
    with no verdict and no word. Judged in the converter's worker as the
    check job reads it, it is refused before anything is converted, and the
    verdict kept for its row."""
    from omnichest3d.webui import mesh_cache

    pack_id, _ = _seed(config, tmp_path, cube_stl, extra={name: writer})
    model_id = _model_id(config, name)
    monkeypatch.setattr(mesh_cache, "get_or_build", lambda *a, **k: pytest.fail("converted"))
    client = _client(config)
    _login(client)

    r = client.get(f"/packs/{pack_id}/models/{model_id}/mesh.stl")

    assert r.status_code == 422 and r.json()["detail"] == NO_VIEW
    assert _check(config, model_id)[0] == kind
    row = _row(client.get(f"/packs/{pack_id}").text, model_id)
    assert "data-viewer-modal" not in row and f'title="{NO_VIEW}"' in row


def test_a_sound_text_stl_is_judged_once_and_converted(config, tmp_path, cube_stl, monkeypatch):
    """A file found sound is converted as before, and its verdict kept: a
    second view reads nothing to judge it."""
    from omnichest3d.webui import mesh_export

    pack_id, model_id = _seed(config, tmp_path, cube_stl, ascii=True)
    client = _client(config)
    _login(client)

    first = client.get(f"/packs/{pack_id}/models/{model_id}/mesh.stl")
    monkeypatch.setattr(mesh_export.MeshConverter, "judge", lambda *a, **k: pytest.fail("judged again"))
    again = client.get(f"/packs/{pack_id}/models/{model_id}/mesh.stl")

    assert first.status_code == 200 and again.status_code == 200
    assert first.content == again.content and len(first.content) > 84
    assert _check(config, model_id) == (None, "")


def test_a_file_the_judge_cannot_read_is_converted_as_before(config, tmp_path, cube_stl, monkeypatch):
    from omnichest3d.webui import mesh_export

    pack_id, model_id = _seed(config, tmp_path, cube_stl, ascii=True)
    monkeypatch.setattr(mesh_export.MeshConverter, "judge", lambda *a, **k: None)
    client = _client(config)
    _login(client)

    assert client.get(f"/packs/{pack_id}/models/{model_id}/mesh.stl").status_code == 200
    assert _check(config, model_id) is None


# --- STEP and IGES ---


def test_a_step_file_is_sent_as_a_mesh_in_its_colors(config, tmp_path):
    boxes = [Box((1, 2, 10), colour=(1, 0, 0)), Box((3, 3, 1), at=(20, 0, 0), colour=(0, 0, 1))]
    pack_id, model_id = _seed_step(config, tmp_path, *boxes)
    client = _client(config)
    _login(client)

    assert "data-viewer-marks" in _row(client.get(f"/packs/{pack_id}").text, model_id)
    r = client.get(f"/packs/{pack_id}/models/{model_id}/mesh.stl")

    assert r.status_code == 200
    assert len(r.content) == 84 + 50 * 24


@pytest.mark.parametrize(
    ("failure", "said"),
    [
        (
            cad_mesh.NotEnoughMemory("why"),
            "Converting this model needs more memory on the server than a conversion may use now. "
            "Try again when more memory is free.",
        ),
        (
            cad_mesh.OverTheMost("why"),
            "Converting this model needs more than 4 GB of memory on the server, the most that a STEP or IGES "
            "file may use.",
        ),
    ],
)
def test_a_step_file_that_needs_too_much_memory_is_a_413(config, tmp_path, monkeypatch, failure, said):
    pack_id, model_id = _seed_step(config, tmp_path, Box((1, 2, 10)))
    client = _client(config)
    _login(client)

    def fails(*args, limits, timeout, **kwargs):
        assert limits.all_cores and limits.seconds < timeout  # the reader answers before it is stopped
        raise failure

    monkeypatch.setattr(mesh_export.MeshConverter, "convert", fails)
    r = client.get(f"/packs/{pack_id}/models/{model_id}/mesh.stl")

    assert (r.status_code, r.json()["detail"]) == (413, said)


def test_an_upright_copy_of_a_step_file_is_never_less_precise(config, tmp_path, monkeypatch):
    pack_id, model_id = _seed_step(config, tmp_path, Box((1, 2, 10)))
    conn = library_db.connect(config.config_path)
    library_db.set_model_orientation(conn, model_id, _TURN_X)
    conn.close()
    client = _client(config)
    _login(client)
    url = f"/packs/{pack_id}/download/{model_id}?upright=1"

    turned = client.get(url)
    assert turned.status_code == 200 and len(turned.content) == 84 + 50 * 12
    [kept] = mesh_cache.cache_dir(config.config_path).glob("*.stl")
    kept.unlink()

    def fails(*args, **kwargs):
        raise cad_mesh.NotEnoughMemory("why")

    monkeypatch.setattr(mesh_export.MeshConverter, "convert_upright", fails)
    r = client.get(url)
    assert r.status_code == 413
    assert "Making this copy at the full precision needs more memory on the server" in r.text
