"""The admin cover picker: choosing one, undoing it, and the four ways a
submitted path must be refused.

The automatic rules give a pack a plausible cover; this is the half that
lets a person overrule one. The fixtures are shaped after the real cases
that motivated it - one library's Tormentors skull bust, whose first
image alphabetically is `Eyes_hi_poly.png`, a part render.
"""

import html as html_module
import os
import re
from io import BytesIO
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from PIL import Image

from omnichest3d import library_db
from omnichest3d.config import Config
from omnichest3d.constants import UNSORTED_CATEGORY_NAME
from omnichest3d.execution import content_index, covers
from omnichest3d.execution.pack_scan import scan_pack
from omnichest3d.execution.reconcile import reconcile_library
from omnichest3d.execution.run_state import UnitRecord
from omnichest3d.library_db import IndexedFile
from omnichest3d.webui.app import create_app
from omnichest3d.webui.auth import hash_password
from tests.said import said_by


def _unversioned(html: str) -> str:
    """The page with each picture's `?v=` taken off: these tests ask
    which picture a page names, not which drawing of it."""
    return re.sub(r"\?v=\d+", "", html)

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


def _login_as_admin(client, display_name="owner", password="testpass123"):
    csrf = _extract_csrf(client.get("/setup").text)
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


def _login_as_viewer(client, config, display_name="viewer", password="testpass123"):
    conn = library_db.connect(config.config_path)
    user_id = library_db.add_user(conn, display_name, role="viewer")
    library_db.set_user_password_hash(conn, user_id, hash_password(password))
    conn.close()
    client.cookies.delete("omnichest_session")
    csrf = _extract_csrf(client.get("/login").text)
    client.post(
        "/login",
        data={"display_name": display_name, "password": password, "csrf_token": csrf},
        follow_redirects=False,
    )


def _jpeg(path: Path, colour=(200, 60, 60)) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    Image.new("RGB", (600, 400), colour).save(path, format="JPEG")
    return path


def _seed_pack(config, tmp_path, name="Tormentors Skull Bust"):
    """A pack in the state the picker exists for: several unnamed root
    images, so an automatic rule fires and picks the wrong one."""
    conn = library_db.connect(config.config_path)
    library_db.initialize_schema(conn)
    dest = tmp_path / "stl_out" / UNSORTED_CATEGORY_NAME / name
    dest.mkdir(parents=True)
    (dest / "model.stl").write_bytes(b"solid")
    _jpeg(dest / "Eyes_hi_poly.jpg", colour=(10, 10, 10))
    _jpeg(dest / "Skull_hi_poly.jpg", colour=(200, 200, 200))
    _jpeg(dest / "Renders" / "hero.jpg", colour=(60, 120, 200))
    record = UnitRecord(
        unit_id=f"unit-{name}",
        display_name=name,
        kind="single_archive",
        sources=["/stl_dl/x.zip"],
        destination_path=str(dest),
        outcome="extracted",
        marketing_strings_db_version=1,
    )
    pack_id = library_db.record_accepted_unit(conn, "run-1", record, scan_pack(dest))
    conn.close()
    return pack_id, dest


def _cover(config, pack_id):
    conn = library_db.connect(config.config_path)
    try:
        return library_db.get_pack_cover(conn, pack_id)
    finally:
        conn.close()


def _cover_bytes(config, pack_id):
    """The rendered bytes, which live in thumbnails.db rather than on
    the row beside them."""
    conn = library_db.connect(config.config_path)
    try:
        return library_db.get_pack_cover_data(conn, pack_id)
    finally:
        conn.close()


def _martillo(config, tmp_path, previews=(("03-Black.stl", ".png"), ("01-Gray.stl", ".png"), ("02-White.stl", ".png"))):
    """Models and their renders and nothing else: each model rendered by
    the backfill, so it has its thumbnail row and `_img_/<stem><suffix>`
    beside it - `.png` for a render of an old version."""
    conn = library_db.connect(config.config_path)
    library_db.initialize_schema(conn)
    dest = tmp_path / "stl_out" / UNSORTED_CATEGORY_NAME / "martillo"
    dest.mkdir(parents=True)
    for name, suffix in previews:
        (dest / name).parent.mkdir(parents=True, exist_ok=True)
        (dest / name).write_bytes(b"solid")
        _jpeg(dest / Path(name).parent / "_img_" / f"{Path(name).stem}{suffix}")
    record = UnitRecord(
        unit_id="unit-martillo",
        display_name="martillo",
        kind="single_archive",
        sources=["/stl_dl/martillo.rar"],
        destination_path=str(dest),
        outcome="extracted",
        marketing_strings_db_version=1,
    )
    pack_id = library_db.record_accepted_unit(conn, "run-1", record, scan_pack(dest))
    for model in conn.execute("SELECT id FROM models WHERE pack_id = ?", (pack_id,)).fetchall():
        library_db.record_thumbnail(conn, model["id"], b"thumbnail")
    conn.close()
    return pack_id, dest


def _model_id(config, pack_id, relative_path) -> int:
    conn = library_db.connect(config.config_path)
    try:
        return conn.execute(
            "SELECT id FROM models WHERE pack_id = ? AND relative_path = ?", (pack_id, relative_path)
        ).fetchone()["id"]
    finally:
        conn.close()


def _tiles(body: str) -> list[str]:
    """What each tile is called, in the order the page shows them."""
    return [html_module.unescape(name) for name in re.findall(r'class="cover-candidate-path" title="([^"]+)"', body)]


def _post_cover(client, pack_id, relative_path=None, *, model_id=None):
    csrf = _extract_csrf(client.get(f"/packs/{pack_id}/cover/choose").text)
    chosen = {"relative_path": relative_path} if model_id is None else {"model_id": model_id}
    return client.post(
        f"/packs/{pack_id}/cover",
        data={**chosen, "csrf_token": csrf},
        follow_redirects=False,
    )


# --- who may use it ---


@pytest.mark.parametrize(
    "method,url",
    [
        ("get", "/packs/{id}/cover/choose"),
        ("post", "/packs/{id}/cover"),
        ("post", "/packs/{id}/cover/clear"),
        ("get", "/packs/{id}/cover/candidate?path=Skull_hi_poly.jpg"),
        ("get", "/packs/{id}/cover/candidate/video?path=turntable.mp4"),
    ],
)
def test_a_viewer_cannot_reach_any_of_it(client, config, tmp_path, method, url):
    _login_as_admin(client)
    pack_id, _dest = _seed_pack(config, tmp_path)
    _login_as_viewer(client, config)

    target = url.format(id=pack_id)
    response = (
        client.get(target)
        if method == "get"
        else client.post(target, data={"relative_path": "x.jpg", "csrf_token": "whatever"})
    )

    assert response.status_code == 403


def test_setting_a_cover_with_the_wrong_csrf_token_is_refused(client, config, tmp_path):
    _login_as_admin(client)
    pack_id, _dest = _seed_pack(config, tmp_path)

    response = client.post(
        f"/packs/{pack_id}/cover",
        data={"relative_path": "Skull_hi_poly.jpg", "csrf_token": "not-the-token"},
        follow_redirects=False,
    )

    assert response.status_code == 403
    assert _cover(config, pack_id) is None


def test_clearing_a_cover_with_the_wrong_csrf_token_is_refused(client, config, tmp_path):
    _login_as_admin(client)
    pack_id, _dest = _seed_pack(config, tmp_path)
    _post_cover(client, pack_id, "Renders/hero.jpg")

    response = client.post(
        f"/packs/{pack_id}/cover/clear", data={"csrf_token": "not-the-token"}, follow_redirects=False
    )

    assert response.status_code == 403
    assert _cover(config, pack_id)["source"] == covers.COVER_SOURCE_ADMIN


# --- what a path may be ---


@pytest.mark.parametrize("escape", ["../../escape.jpg", "Renders/../../../escape.jpg", "{absolute}"])
def test_a_path_that_leaves_the_pack_is_refused_even_when_it_is_a_real_image(
    client, config, tmp_path, escape
):
    """Whatever this route accepts is written into
    `pack_covers.relative_path`, and /packs/{id}/cover/full hands that
    straight to FileResponse - so a path that escapes the pack is a way
    to read files elsewhere on the host through the library.

    Every path here points at a REAL, READABLE JPEG outside the pack, on
    purpose: `../../etc/passwd` is refused by the extension check and
    proves nothing about containment. Only a target that would otherwise
    succeed can tell whether the guard is there.
    """
    _login_as_admin(client)
    pack_id, dest = _seed_pack(config, tmp_path)
    _jpeg(tmp_path / "stl_out" / "escape.jpg", colour=(1, 2, 3))
    _jpeg(tmp_path / "outside.jpg", colour=(1, 2, 3))
    relative_path = escape.format(absolute=str(tmp_path / "outside.jpg"))

    response = _post_cover(client, pack_id, relative_path)

    assert response.status_code == 303
    assert "error" in said_by(response)
    assert _cover(config, pack_id) is None


def test_a_symlink_out_of_the_pack_is_refused(client, config, tmp_path):
    """ensure_within resolves both sides, so the guard is about where a
    path ENDS UP rather than how it is spelled."""
    _login_as_admin(client)
    pack_id, dest = _seed_pack(config, tmp_path)
    _jpeg(tmp_path / "outside.jpg", colour=(1, 2, 3))
    (dest / "innocent.jpg").symlink_to(tmp_path / "outside.jpg")

    response = _post_cover(client, pack_id, "innocent.jpg")

    assert response.status_code == 303
    assert "error" in said_by(response)
    assert _cover(config, pack_id) is None


@pytest.mark.parametrize("relative_path", ["model.stl", "not-here.jpg", "Renders", "../../etc/passwd"])
def test_a_path_that_is_not_an_image_in_this_pack_is_refused(client, config, tmp_path, relative_path):
    _login_as_admin(client)
    pack_id, _dest = _seed_pack(config, tmp_path)

    response = _post_cover(client, pack_id, relative_path)

    assert response.status_code == 303
    assert "error" in said_by(response)
    assert _cover(config, pack_id) is None


@pytest.mark.parametrize("escape", ["../../escape.jpg", "{absolute}"])
def test_a_candidate_outside_the_pack_is_a_404(client, config, tmp_path, escape):
    """The candidate endpoint renders whatever it is given, so without
    the same guard it is a way to READ an arbitrary image off the host -
    downsampled, but readable. Both targets are real JPEGs that would
    render fine if the guard were not there."""
    _login_as_admin(client)
    pack_id, _dest = _seed_pack(config, tmp_path)
    _jpeg(tmp_path / "stl_out" / "escape.jpg", colour=(1, 2, 3))
    _jpeg(tmp_path / "outside.jpg", colour=(1, 2, 3))
    path = escape.format(absolute=str(tmp_path / "outside.jpg"))

    response = client.get(f"/packs/{pack_id}/cover/candidate", params={"path": path})

    assert response.status_code == 404


# --- choosing one ---


def test_the_picker_lists_the_packs_images_root_first(client, config, tmp_path):
    _login_as_admin(client)
    pack_id, _dest = _seed_pack(config, tmp_path)

    body = client.get(f"/packs/{pack_id}/cover/choose").text

    listed = re.findall(r'name="relative_path" value="([^"]+)"', body)
    assert listed == ["Eyes_hi_poly.jpg", "Skull_hi_poly.jpg", "Renders/hero.jpg"]


def test_a_pack_with_no_images_can_still_pick_a_model_preview(client, config, tmp_path):
    """The reported fault, in the shape it was reported in. `martillo`
    holds three .stl files and no picture at all, so the picker offered
    nothing and its thumbnail could not be changed - while
    `martillo/_img_/` held a render of each of the three models.

    `_img_` is excluded from AUTOMATIC detection on purpose (a model
    render picked by filename is the fallback dressed as the thing that
    replaces the fallback) and that exclusion is what has to NOT apply
    here. No schema change is involved: `_img_/<stem>.png` is a file
    inside the pack, so it is already a legal cover path.

    A render is offered by its model - the database knows which models
    have one, not which suffix it has - so the backfill's thumbnails are
    recorded here, as a real library has them, and the choice comes back
    as the file that is really there.
    """
    _login_as_admin(client)
    pack_id, _dest = _martillo(config, tmp_path)

    body = client.get(f"/packs/{pack_id}/cover/choose").text

    assert _tiles(body) == ["01-Gray.stl", "02-White.stl", "03-Black.stl"]
    assert re.findall(r'name="relative_path"', body) == []
    response = _post_cover(client, pack_id, model_id=_model_id(config, pack_id, "01-Gray.stl"))

    assert response.status_code == 303
    row = _cover(config, pack_id)
    assert row["relative_path"] == "_img_/01-Gray.png"
    assert row["source"] == covers.COVER_SOURCE_ADMIN
    assert row["generated_at"] is not None


def test_a_model_preview_is_still_never_an_automatic_cover(client, config, tmp_path):
    """The other half of the inversion, pinned so widening the picker
    cannot quietly widen the rules: the same `_img_` file the picker
    offers must not become a cover on its own."""
    _login_as_admin(client)
    conn = library_db.connect(config.config_path)
    library_db.initialize_schema(conn)
    dest = tmp_path / "stl_out" / UNSORTED_CATEGORY_NAME / "martillo"
    dest.mkdir(parents=True)
    (dest / "model.stl").write_bytes(b"solid")
    _jpeg(dest / "_img_" / "model.png")
    record = UnitRecord(
        unit_id="unit-martillo",
        display_name="martillo",
        kind="single_archive",
        sources=["/stl_dl/martillo.rar"],
        destination_path=str(dest),
        outcome="extracted",
        marketing_strings_db_version=1,
    )
    pack_id = library_db.record_accepted_unit(conn, "run-1", record, scan_pack(dest))
    conn.close()

    reconcile_library(config)

    assert _cover(config, pack_id) is None


def test_choosing_a_cover_records_it_AND_renders_it_in_the_same_request(client, config, tmp_path):
    """The trap this pins: set_pack_cover nulls the stored thumbnail
    whenever the path changes, and every page treats "has a cover" as
    "generated_at is not null". A route that recorded the choice without
    rendering it would leave the pack showing a borrowed model thumbnail
    behind an 'admin' row no automatic rule may replace - so the click
    would look like it had done nothing, permanently."""
    _login_as_admin(client)
    pack_id, _dest = _seed_pack(config, tmp_path)

    response = _post_cover(client, pack_id, "Renders/hero.jpg")

    assert response.status_code == 303
    assert response.headers["location"] == f"/packs/{pack_id}"
    row = _cover(config, pack_id)
    assert row["relative_path"] == "Renders/hero.jpg"
    assert row["source"] == covers.COVER_SOURCE_ADMIN
    assert row["generated_at"] is not None
    assert _cover_bytes(config, pack_id)[:2] == b"\xff\xd8"  # JPEG


def test_an_image_that_will_not_decode_changes_nothing(client, config, tmp_path):
    """Rendering happens BEFORE the row is written, so a cover that
    cannot be produced is refused with a message rather than leaving an
    unrenderable admin choice in place of a working automatic one."""
    _login_as_admin(client)
    pack_id, dest = _seed_pack(config, tmp_path)
    (dest / "broken.jpg").write_bytes(b"this is not a JPEG at all")
    reconcile_library(config)
    before = _cover(config, pack_id)

    response = _post_cover(client, pack_id, "broken.jpg")

    assert response.status_code == 303
    assert "error" in said_by(response)
    after = _cover(config, pack_id)
    assert after["relative_path"] == before["relative_path"]
    assert after["source"] == before["source"]


def test_an_admin_choice_survives_a_reconcile_pass(client, config, tmp_path):
    _login_as_admin(client)
    pack_id, _dest = _seed_pack(config, tmp_path)
    _post_cover(client, pack_id, "Renders/hero.jpg")

    reconcile_library(config)

    row = _cover(config, pack_id)
    assert row["relative_path"] == "Renders/hero.jpg"
    assert row["source"] == covers.COVER_SOURCE_ADMIN


def test_clearing_restores_the_automatic_pick_in_the_same_request(client, config, tmp_path):
    """Clearing the row alone would leave the pack with no cover until
    someone reconciled the whole library, which reads as the button
    having broken the pack rather than undone a choice."""
    _login_as_admin(client)
    pack_id, _dest = _seed_pack(config, tmp_path)
    _post_cover(client, pack_id, "Renders/hero.jpg")
    csrf = _extract_csrf(client.get(f"/packs/{pack_id}/cover/choose").text)

    response = client.post(
        f"/packs/{pack_id}/cover/clear", data={"csrf_token": csrf}, follow_redirects=False
    )

    assert response.status_code == 303
    row = _cover(config, pack_id)
    assert row["relative_path"] == "Eyes_hi_poly.jpg"
    assert row["source"] == covers.COVER_SOURCE_FIRST_IMAGE
    assert row["generated_at"] is not None


def test_a_candidate_thumbnail_is_a_small_jpeg_with_a_validator(client, config, tmp_path):
    _login_as_admin(client)
    pack_id, _dest = _seed_pack(config, tmp_path)

    response = client.get(f"/packs/{pack_id}/cover/candidate", params={"path": "Renders/hero.jpg"})

    assert response.status_code == 200
    assert response.headers["content-type"] == "image/jpeg"
    etag = response.headers["etag"]
    again = client.get(
        f"/packs/{pack_id}/cover/candidate",
        params={"path": "Renders/hero.jpg"},
        headers={"If-None-Match": etag},
    )
    assert again.status_code == 304


def test_every_candidate_offers_a_bigger_look_on_hover(client, config, tmp_path):
    """The picker is where somebody decides BETWEEN images, and the grid
    renders them at 256 px - so this is the page the hover preview is
    worth the most on.

    The raw attribute holds `&amp;`, which is how an ampersand is
    written inside one; the browser hands the script the decoded URL.
    Asserting on the raw text alone once produced a bug that was not
    there, so this asserts on both forms."""
    _login_as_admin(client)
    pack_id, _dest = _seed_pack(config, tmp_path)

    r = client.get(f"/packs/{pack_id}/cover/choose")

    sources = re.findall(r'<img src="(/packs/\d+/cover/candidate\?path=[^"]+)"', r.text)
    previews = re.findall(r'data-preview="([^"]+)"', r.text)
    assert sources, "no candidates on the page"
    assert len(previews) == len(sources)
    assert all(preview == f"{source}&amp;size=full" for preview, source in zip(previews, sources, strict=True))
    assert html_module.unescape(previews[0]) == f"{sources[0]}&size=full"


def test_the_hover_size_is_a_bigger_render_with_a_validator_of_its_own(client, config, tmp_path):
    """Same URL path, same file, same mtime. Without the size in the
    ETag the browser would answer the hover request out of the cache it
    filled for the grid, and the preview would be the 256 px copy - a
    panel that magnifies nothing."""
    _login_as_admin(client)
    pack_id, _dest = _seed_pack(config, tmp_path)
    params = {"path": "Skull_hi_poly.jpg"}

    small = client.get(f"/packs/{pack_id}/cover/candidate", params=params)
    large = client.get(f"/packs/{pack_id}/cover/candidate", params={**params, "size": "full"})

    from omnichest3d.webui import routes_admin_packs

    # The source fitted to the preview size and never upscaled - 600x400 at
    # the shipped 1024, smaller in the suite, which renders previews at 320
    # (tests/conftest.py). Still bigger than the row's copy either way,
    # which is what this test is about.
    fitted = Image.new("RGB", (600, 400))
    fitted.thumbnail((routes_admin_packs.PREVIEW_SIZE_PX,) * 2)
    assert max(Image.open(BytesIO(small.content)).size) == 256
    assert Image.open(BytesIO(large.content)).size == fitted.size
    assert max(fitted.size) > 256
    assert small.headers["etag"] != large.headers["etag"]
    still_fetched = client.get(
        f"/packs/{pack_id}/cover/candidate",
        params={**params, "size": "full"},
        headers={"If-None-Match": small.headers["etag"]},
    )
    assert still_fetched.status_code == 200


def test_a_size_nobody_defined_renders_the_cheap_one(client, config, tmp_path):
    """Reached straight from a query string, like every other value
    here, and a hand-typed one should cost the page nothing."""
    _login_as_admin(client)
    pack_id, _dest = _seed_pack(config, tmp_path)

    r = client.get(f"/packs/{pack_id}/cover/candidate", params={"path": "Skull_hi_poly.jpg", "size": "enormous"})

    assert max(Image.open(BytesIO(r.content)).size) == 256


def test_the_choose_page_404s_for_an_unknown_pack(client, config, tmp_path):
    _login_as_admin(client)

    assert client.get("/packs/999999/cover/choose").status_code == 404


# --- listed from the database ---


def _index(config, pack_id, dest):
    conn = library_db.connect(config.config_path)
    try:
        content_index.index_pack(conn, pack_id, dest)
    finally:
        conn.close()


def test_the_picker_lists_candidates_from_the_content_index_without_walking(client, config, tmp_path, monkeypatch):
    """One library's `_Warhammer` - 63,676 files in 6,496 folders - took
    55 s to open here, because both lists walked the pack on the share.
    Once the content index holds the pack neither does: nothing under the
    pack's folder is listed during the request. (Every request looks at
    each library's own folder - library_folders.state - which is one
    listing, not the pack's.) The order is the rules' own: the root
    first, then by depth, digits as numbers.

    An image put in the pack after the index was written is not listed:
    the page shows what the last reading found, as the pack page does."""
    _login_as_admin(client)
    pack_id, dest = _martillo(config, tmp_path, previews=(("Base.stl", ".jpg"), ("Arms/Left.stl", ".png")))
    for name in ("Renders/img10.jpg", "Renders/img2.jpg", "box.jpg"):
        _jpeg(dest / name)
    _index(config, pack_id, dest)
    _jpeg(dest / "after.jpg")
    listed: list[Path] = []
    real_scandir, real_walk = os.scandir, os.walk

    def scandir(path=".", *args, **kwargs):
        if isinstance(path, (str, os.PathLike)):
            listed.append(Path(path))
        return real_scandir(path, *args, **kwargs)

    def walk(top, *args, **kwargs):
        listed.append(Path(top))
        return real_walk(top, *args, **kwargs)

    monkeypatch.setattr(os, "scandir", scandir)
    monkeypatch.setattr(os, "walk", walk)
    body = client.get(f"/packs/{pack_id}/cover/choose").text
    monkeypatch.undo()

    assert [path for path in listed if path == dest or dest in path.parents] == []
    assert _tiles(body) == ["box.jpg", "Renders/img2.jpg", "Renders/img10.jpg", "Base.stl", "Arms/Left.stl"]
    assert "has not read this pack" not in body


def test_a_pack_the_index_has_not_read_is_walked_and_says_so(client, config, tmp_path):
    _login_as_admin(client)
    pack_id, _dest = _seed_pack(config, tmp_path)

    body = client.get(f"/packs/{pack_id}/cover/choose").text

    assert _tiles(body) == ["Eyes_hi_poly.jpg", "Skull_hi_poly.jpg", "Renders/hero.jpg"]
    assert "The library has not read this pack's files yet" in body


def test_a_pack_of_thousands_of_images_arrives_a_chunk_at_a_time(client, config, tmp_path):
    """It used to be 500 tiles and a line saying the rest were not
    listed. Every image is reachable now, 120 at a time: the sentinel
    asks for the next chunk, and with no JavaScript it is a link to the
    page showing it. A chunk's forms carry the walk through a selection,
    or choosing in one would drop the reader out of the queue."""
    _login_as_admin(client)
    pack_id, _dest = _seed_pack(config, tmp_path)
    other, _ = _seed_pack(config, tmp_path, name="Second Pack")
    conn = library_db.connect(config.config_path)
    library_db.write_pack_files(
        conn, pack_id, [IndexedFile(f"Renders/{n}.jpg", 1, 1, 0, b"") for n in range(130)]
    )
    library_db.mark_pack_indexed(conn, pack_id)
    conn.close()
    walking = {"queue": str(other), "qtotal": 2, "back": "/packs"}

    body = client.get(f"/packs/{pack_id}/cover/choose", params=walking).text

    assert _tiles(body) == [f"Renders/{n}.jpg" for n in range(120)]
    sentinel = re.search(r'<a class="scroll-more" href="([^"]+)"\s+hx-get="([^"]+)"', body)
    assert sentinel
    page_url, chunk_url = (html_module.unescape(url) for url in sentinel.groups())
    chunk = client.get(chunk_url).text
    assert _tiles(chunk) == [f"Renders/{n}.jpg" for n in range(120, 130)]
    assert "scroll-more" not in chunk
    assert chunk.count('name="csrf_token"') == 10
    assert chunk.count(f'name="queue" value="{other}"') == 10
    assert _tiles(client.get(page_url).text) == [f"Renders/{n}.jpg" for n in range(120, 130)]


def test_a_render_is_chosen_by_its_model_and_found_under_either_suffix(client, config, tmp_path):
    """Which suffix a render has is not recorded: one of an
    old version is still a `.png`. The tile is the stored thumbnail, its hover the pack page's own
    preview route, and the file that is really there is what is stored."""
    _login_as_admin(client)
    pack_id, _dest = _martillo(config, tmp_path, previews=(("Base.stl", ".jpg"), ("Arms/Left.stl", ".png")))
    base = _model_id(config, pack_id, "Base.stl")
    left = _model_id(config, pack_id, "Arms/Left.stl")

    body = _unversioned(client.get(f"/packs/{pack_id}/cover/choose").text)
    assert f'<img src="/thumbnails/{base}" alt="" loading="lazy"' in body
    assert f'data-preview="/packs/{pack_id}/preview/{base}"' in body

    _post_cover(client, pack_id, model_id=base)
    assert _cover(config, pack_id)["relative_path"] == "_img_/Base.jpg"
    _post_cover(client, pack_id, model_id=left)
    assert _cover(config, pack_id)["relative_path"] == "Arms/_img_/Left.png"

    body = client.get(f"/packs/{pack_id}/cover/choose").text
    current = re.search(r'class="cover-candidate is-current">(.*?)</form>', body, re.S)
    assert current
    assert f'name="model_id" value="{left}"' in current.group(1)
    assert "Current cover" in current.group(1)


def test_a_model_of_another_pack_or_with_no_render_on_disk_is_refused(client, config, tmp_path):
    _login_as_admin(client)
    pack_id, dest = _martillo(config, tmp_path, previews=(("Base.stl", ".jpg"),))
    elsewhere, _ = _seed_pack(config, tmp_path)

    response = _post_cover(client, pack_id, model_id=_model_id(config, elsewhere, "model.stl"))

    assert response.status_code == 303
    assert "That model is not in this pack" in said_by(response).get("error", "")
    (dest / "_img_" / "Base.jpg").unlink()
    response = _post_cover(client, pack_id, model_id=_model_id(config, pack_id, "Base.stl"))
    assert "has no full-size picture" in said_by(response).get("error", "")
    response = _post_cover(client, pack_id)
    assert "No picture was chosen" in said_by(response).get("error", "")
    assert _cover(config, pack_id) is None


def test_a_render_is_offered_once_and_only_when_it_is_the_tools(client, config, tmp_path):
    """Two models of one stem in one folder share `_img_/<stem>.jpg`, so
    it is one tile. A picture the archive carried into `_img_` is the
    author's: it is among the images, and not offered a second time as
    the render of the model it is named after. A model rendered while
    its library was read-only has no render on disk yet, so it is not
    offered at all."""
    _login_as_admin(client)
    pack_id, dest = _martillo(
        config,
        tmp_path,
        previews=(("Base.stl", ".jpg"), ("Base.obj", ".jpg"), ("Bust.stl", ".png"), ("Owed.stl", ".jpg")),
    )
    conn = library_db.connect(config.config_path)
    library_db.record_pack_original_images(conn, pack_id, ["_img_/Bust.png"])
    with conn:
        conn.execute("UPDATE models SET preview_owed = 1 WHERE pack_id = ? AND relative_path = 'Owed.stl'", (pack_id,))
    conn.close()
    _index(config, pack_id, dest)

    body = client.get(f"/packs/{pack_id}/cover/choose").text

    assert _tiles(body) == ["_img_/Bust.png", "Base.obj"]


# --- a video chosen by hand ---


def _with_videos(config, tmp_path, make_video):
    """The Tormentors pack with a turntable at its root, an assembly clip
    one folder down and an .avi no browser plays, indexed as a reading
    leaves it."""
    pack_id, dest = _seed_pack(config, tmp_path)
    make_video(dest / "turntable.mp4")
    make_video(dest / "Renders" / "assembly.mp4")
    make_video(dest / "Old" / "promo.avi")
    (dest / "__MACOSX").mkdir()
    (dest / "__MACOSX" / "._turntable.mp4").write_bytes(b"\x00" * 16)
    _index(config, pack_id, dest)
    return pack_id, dest


def test_the_picker_offers_the_packs_videos_after_its_images(client, config, tmp_path, make_video):
    """Every depth, root first, as the images; never what a Mac left. The
    hover plays a video a browser can, and shows the frame of one it
    cannot."""
    _login_as_admin(client)
    pack_id, _dest = _with_videos(config, tmp_path, make_video)

    body = client.get(f"/packs/{pack_id}/cover/choose").text

    assert "<h3>Videos in this pack</h3>" in body
    assert _tiles(body) == [
        "Eyes_hi_poly.jpg", "Skull_hi_poly.jpg", "Renders/hero.jpg",
        "turntable.mp4", "Old/promo.avi", "Renders/assembly.mp4",
    ]
    assert f'data-preview-video="/packs/{pack_id}/cover/candidate/video?path=turntable.mp4"' in body
    assert "candidate/video?path=Old/promo.avi" not in body
    assert body.count('<span class="pack-thumb-video"') == 3


def test_a_pack_the_index_has_not_read_offers_its_videos_from_its_folder(client, config, tmp_path, make_video):
    _login_as_admin(client)
    pack_id, dest = _seed_pack(config, tmp_path)
    make_video(dest / "Renders" / "assembly.mp4")

    assert "Renders/assembly.mp4" in _tiles(client.get(f"/packs/{pack_id}/cover/choose").text)


def test_a_video_s_tile_is_a_frame_of_it_with_a_validator(client, config, tmp_path, make_video):
    _login_as_admin(client)
    pack_id, _dest = _with_videos(config, tmp_path, make_video)

    small = client.get(f"/packs/{pack_id}/cover/candidate", params={"path": "Old/promo.avi"})
    large = client.get(f"/packs/{pack_id}/cover/candidate", params={"path": "Old/promo.avi", "size": "full"})

    assert small.status_code == large.status_code == 200
    assert small.headers["content-type"] == "image/jpeg"
    assert Image.open(BytesIO(small.content)).size == (64, 64)
    assert small.headers["etag"] != large.headers["etag"]
    again = client.get(
        f"/packs/{pack_id}/cover/candidate",
        params={"path": "Old/promo.avi"},
        headers={"If-None-Match": small.headers["etag"]},
    )
    assert again.status_code == 304


def test_the_hover_plays_a_video_straight_off_disk(client, config, tmp_path, make_video):
    _login_as_admin(client)
    pack_id, dest = _with_videos(config, tmp_path, make_video)

    response = client.get(f"/packs/{pack_id}/cover/candidate/video", params={"path": "Renders/assembly.mp4"})

    assert response.status_code == 200
    assert response.content == (dest / "Renders" / "assembly.mp4").read_bytes()
    assert response.headers["accept-ranges"] == "bytes"


@pytest.mark.parametrize("path", ["Old/promo.avi", "Skull_hi_poly.jpg", "../../outside.mp4", "missing.mp4"])
def test_the_hover_plays_only_a_video_a_browser_plays_in_this_pack(client, config, tmp_path, make_video, path):
    _login_as_admin(client)
    pack_id, _dest = _with_videos(config, tmp_path, make_video)
    make_video(tmp_path / "stl_out" / "outside.mp4")

    response = client.get(f"/packs/{pack_id}/cover/candidate/video", params={"path": path})

    assert response.status_code == 404


def _post_video(client, pack_id, video_path):
    csrf = _extract_csrf(client.get(f"/packs/{pack_id}/cover/choose").text)
    return client.post(
        f"/packs/{pack_id}/cover", data={"video_path": video_path, "csrf_token": csrf}, follow_redirects=False
    )


def test_choosing_a_video_makes_it_the_cover_as_an_automatic_video_cover_is(client, config, tmp_path, make_video):
    """The row an automatic video cover has - its poster as the picture,
    beside it in `_img_`, the video beside that, the hash the video's -
    under the admin's source; drawn in the same request, and the card
    plays it."""
    _login_as_admin(client)
    pack_id, dest = _with_videos(config, tmp_path, make_video)

    response = _post_video(client, pack_id, "Renders/assembly.mp4")

    assert response.status_code == 303
    row = _cover(config, pack_id)
    assert row["source"] == covers.COVER_SOURCE_ADMIN
    assert row["video_path"] == "Renders/assembly.mp4"
    assert row["relative_path"] == "_img_/Renders/assembly.poster.jpg"
    assert row["source_sha1"] == covers.sha1_of(dest / "Renders" / "assembly.mp4")
    assert (dest / "_img_" / "Renders" / "assembly.poster.jpg").is_file()
    assert row["generated_at"] is not None
    assert _cover_bytes(config, pack_id)[:2] == b"\xff\xd8"
    assert client.get(f"/packs/{pack_id}/cover/video").content == (dest / "Renders" / "assembly.mp4").read_bytes()

    page = client.get(f"/packs/{pack_id}/cover/choose").text
    assert re.search(r"currently <strong>Renders/assembly\.mp4</strong>, chosen by\s+an admin", page)
    tile = next(t for t in page.split('<form method="post"') if 'value="Renders/assembly.mp4"' in t)
    assert "is-current" in tile and "Current cover" in tile


def test_a_poster_already_there_is_drawn_again_from_the_video_chosen(client, config, tmp_path, make_video):
    """A poster left from an earlier file of the same name is not the
    frame the person was shown."""
    _login_as_admin(client)
    pack_id, dest = _with_videos(config, tmp_path, make_video)
    _jpeg(dest / "_img_" / "turntable.poster.jpg", colour=(255, 0, 255))

    _post_video(client, pack_id, "turntable.mp4")

    with Image.open(dest / "_img_" / "turntable.poster.jpg") as poster:
        assert poster.size == (64, 64)


def test_a_video_that_will_not_decode_changes_nothing(client, config, tmp_path, make_video):
    _login_as_admin(client)
    pack_id, dest = _with_videos(config, tmp_path, make_video)
    (dest / "broken.mp4").write_bytes(b"\x00\x00\x00 ftypisom-not-really-a-video")

    response = _post_video(client, pack_id, "broken.mp4")

    assert said_by(response)["error"].startswith("broken.mp4 could not be used as a cover: ")
    assert _cover(config, pack_id) is None


@pytest.mark.parametrize(
    "path,said",
    [
        ("Skull_hi_poly.jpg", "Skull_hi_poly.jpg is not a video"),
        ("missing.mp4", "missing.mp4 is not a file in this pack"),
    ],
)
def test_a_path_that_is_not_a_video_in_this_pack_is_refused(client, config, tmp_path, make_video, path, said):
    _login_as_admin(client)
    pack_id, _dest = _with_videos(config, tmp_path, make_video)

    response = _post_video(client, pack_id, path)

    assert said_by(response)["error"] == said
    assert _cover(config, pack_id) is None


def test_a_video_outside_the_pack_is_refused(client, config, tmp_path, make_video):
    _login_as_admin(client)
    pack_id, _dest = _with_videos(config, tmp_path, make_video)
    make_video(tmp_path / "stl_out" / "outside.mp4")

    response = _post_video(client, pack_id, "../../outside.mp4")

    assert "error" in said_by(response)
    assert _cover(config, pack_id) is None


def test_back_to_the_automatic_pick_after_a_video(client, config, tmp_path, make_video):
    _login_as_admin(client)
    pack_id, _dest = _with_videos(config, tmp_path, make_video)
    _post_video(client, pack_id, "turntable.mp4")
    csrf = _extract_csrf(client.get(f"/packs/{pack_id}/cover/choose").text)

    client.post(f"/packs/{pack_id}/cover/clear", data={"csrf_token": csrf}, follow_redirects=False)

    # The rules again: the pack's first root image, its video not being
    # named after it.
    assert (_cover(config, pack_id)["source"], _cover(config, pack_id)["video_path"]) == ("first_image", None)
