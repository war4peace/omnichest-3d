"""Read again: one pack's models, content index and cover brought in line
with its folder from its page (architecture.md,
"Reconcile", *One pack is read again on its own*).

Shaped after the case it was built for: a cover picture put into one pack
of Models with Windows Explorer, byte for byte the cover of another pack
holding the same models one folder deeper.
"""

import dataclasses
import html
import re
import shutil
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import pytest
from fastapi.testclient import TestClient
from PIL import Image

from omnichest3d import library_db, library_folders
from omnichest3d.config import Config
from omnichest3d.constants import UNSORTED_CATEGORY_NAME
from omnichest3d.execution import content_index, covers
from omnichest3d.execution.reconcile import ReadAgainRefused, read_pack_again, reconcile_library, refresh_pack
from omnichest3d.naming.marketing_strings import load_with_override
from omnichest3d.webui import library_lock as lib_lock
from omnichest3d.webui import routes_admin_jobs
from omnichest3d.webui.app import create_app
from omnichest3d.webui.auth import hash_password
from tests.said import said_by

GOLDEN_ARK = "Golden Ark Fanart - Galius Thunderhorn on Chickenleg"
TARCISIO = "Tarcisio Caleiro Golden Ark Fanart Galius Thunderhorn on Chickenleg"
NESTED = "Tarcisio_Caleiro_Golden_Ark/stl"


def _config(tmp_path) -> Config:
    return Config(
        stl_dl_path=tmp_path / "stl_dl",
        stl_tmp_path=tmp_path / "stl_tmp",
        stl_out_path=tmp_path / "stl_out",
        config_path=tmp_path / "config",
        log_level="INFO",
        free_space_floor_gb=50.0,
        free_space_safety_margin=1.15,
        # No thumbnail backfill behind a press here: the tests of what
        # Read again hands it turn it on and stand in for it.
        render_after_run=False,
    )


@pytest.fixture
def config(tmp_path):
    (tmp_path / "config").mkdir()
    return _config(tmp_path)


def _jpeg(path: Path, colour=(200, 60, 60)) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    Image.new("RGB", (600, 400), colour).save(path, format="JPEG")
    return path


def _pack(config, name, files, category=UNSORTED_CATEGORY_NAME) -> Path:
    folder = config.stl_out_path / category / name
    folder.mkdir(parents=True)
    for relative_path, data in files.items():
        target = folder / relative_path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(data)
    return folder


def _models(prefix=""):
    return {f"{prefix}{name}.stl": f"solid {name}".encode() * 40 for name in ("Head", "Saddle", "Base")}


def _read(config) -> None:
    """A whole reading, as an import's: adopts the packs and picks their
    covers."""
    reconcile_library(config)


def _conn(config):
    conn = library_db.connect(config.config_path)
    library_db.initialize_schema(conn)
    return conn


def _pack_id(conn, folder: Path) -> int:
    return library_db.find_pack_by_stl_out_path(conn, str(folder))["id"]


def _again(conn, pack_id):
    return read_pack_again(conn, pack_id, load_with_override(Path("/nonexistent")), prefer_video=True)


@pytest.fixture
def golden_ark(config):
    """Two packs: the same three models, one of them one folder deeper
    and with a picture, the other with none."""
    bare = _pack(config, GOLDEN_ARK, _models())
    twin = _pack(config, TARCISIO, _models(f"{NESTED}/"))
    _jpeg(twin / "photo_2022-05-13_17-08-39.jpg")
    _read(config)
    conn = _conn(config)
    # Both indexed once, as the library's index pass leaves them.
    for folder in (bare, twin):
        _again(conn, _pack_id(conn, folder))
    yield conn, bare, twin
    conn.close()


def test_a_picture_put_in_by_hand_is_read_and_becomes_the_cover(config):
    folder = _pack(config, "Skull Bust", _models())
    _read(config)
    conn = _conn(config)
    pack_id = _pack_id(conn, folder)
    _again(conn, pack_id)
    assert library_db.get_pack_cover(conn, pack_id) is None

    _jpeg(folder / "Skull Bust hero.jpg")
    reading = _again(conn, pack_id)

    assert reading.new_files == ["Skull Bust hero.jpg"]
    cover = library_db.get_pack_cover(conn, pack_id)
    assert (cover["relative_path"], cover["source"]) == ("Skull Bust hero.jpg", covers.COVER_SOURCE_ONLY_IMAGE)
    assert cover["generated_at"] is not None and library_db.get_pack_cover_data(conn, pack_id)
    assert covers.indexed_pack_images(conn, pack_id) == ["Skull Bust hero.jpg"]
    assert reading.summary() == (
        "Read again. New since the last reading: “Skull Bust hero.jpg”. Its cover is now “Skull Bust hero.jpg”."
    )


def test_another_packs_cover_is_not_taken_and_that_pack_keeps_it(golden_ark):
    """The deleting sweep a run's one-pack path uses would take the
    twin's cover too: neither would have one."""
    conn, bare, twin = golden_ark
    bare_id, twin_id = _pack_id(conn, bare), _pack_id(conn, twin)
    assert library_db.get_pack_cover(conn, twin_id)["source"] == covers.COVER_SOURCE_ONLY_IMAGE
    shutil.copyfile(twin / "photo_2022-05-13_17-08-39.jpg", bare / "Galius Thunderhorn On Chickenleg.jpg")

    reading = _again(conn, bare_id)

    assert library_db.get_pack_cover(conn, bare_id) is None
    assert library_db.get_pack_cover(conn, twin_id)["relative_path"] == "photo_2022-05-13_17-08-39.jpg"
    assert reading.shared_with == [TARCISIO]
    # Choose cover lists it now, for an admin to take by hand.
    assert covers.indexed_pack_images(conn, bare_id) == ["Galius Thunderhorn On Chickenleg.jpg"]
    assert reading.summary() == (
        "Read again. New since the last reading: “Galius Thunderhorn On Chickenleg.jpg”. "
        f"“Galius Thunderhorn On Chickenleg.jpg” is the same picture as the cover of “{TARCISIO}”, so it is not "
        "made this pack's cover by itself: it can be chosen by hand."
    )


def test_a_picture_several_packs_hold_is_not_given_back(config):
    """A vendor's logo: a reading of the library takes it from every pack
    that has it, and no pack has it for a cover any more."""
    logo = b""
    folders = []
    for number in range(3):
        folder = _pack(config, f"Statue {number}", {f"statue {number}.stl": b"x" * (number + 1)})
        if not logo:
            _jpeg(folder / "logo.jpg")
            logo = (folder / "logo.jpg").read_bytes()
        (folder / "logo.jpg").write_bytes(logo)
        folders.append(folder)
    _read(config)
    conn = _conn(config)
    ids = [_pack_id(conn, folder) for folder in folders]
    for pack_id in ids:
        content_index.index_pack(conn, pack_id, folders[ids.index(pack_id)])
    _read(config)
    assert [library_db.get_pack_cover(conn, pack_id) for pack_id in ids] == [None] * 3
    (folders[0] / "base.stl").write_bytes(b"base")

    reading = _again(conn, ids[0])

    assert library_db.get_pack_cover(conn, ids[0]) is None
    assert reading.shared_with == ["Statue 1", "Statue 2"]
    assert "“logo.jpg” is a picture also in “Statue 1” and 1 other pack, so it is not made" in reading.summary()


def test_a_cover_stays_when_another_pack_comes_to_hold_the_picture(config):
    """Only a reading of the library can say that it is no pack's."""
    one, two = _pack(config, "Knight", _models()), _pack(config, "Horse", {"horse.stl": b"horse"})
    _jpeg(one / "front.jpg")  # not named as its pack, which no rule takes away
    _read(config)
    conn = _conn(config)
    _again(conn, _pack_id(conn, one))
    shutil.copyfile(one / "front.jpg", two / "rider.jpg")
    (two / "horse.jpg").write_bytes(b"")
    _again(conn, _pack_id(conn, two))

    reading = _again(conn, _pack_id(conn, one))

    assert library_db.get_pack_cover(conn, _pack_id(conn, one))["relative_path"] == "front.jpg"
    assert reading.shared_pick is None


def test_a_pack_holding_the_same_models_is_the_same_pack_and_does_not_count(config):
    """Two packs whose models are the same paths and sizes are one pack
    kept twice (library_db.shared_among_packs): their picture is theirs."""
    one = _pack(config, "Dragon", _models())
    two = _pack(config, "Dragon copy", _models(), category="Fantasy")
    _jpeg(two / "dragon.jpg")
    _read(config)
    conn = _conn(config)
    one_id = _pack_id(conn, one)
    _again(conn, one_id)
    shutil.copyfile(two / "dragon.jpg", one / "dragon.jpg")

    reading = _again(conn, one_id)

    assert library_db.get_pack_cover(conn, one_id)["relative_path"] == "dragon.jpg"
    assert reading.shared_pick is None
    assert library_db.get_pack_cover(conn, _pack_id(conn, two))["relative_path"] == "dragon.jpg"


def test_an_automatic_cover_follows_the_rules_again(config):
    folder = _pack(config, "Knight", {**_models(), "b.jpg": b""})
    _jpeg(folder / "b.jpg", colour=(1, 2, 3))
    _read(config)
    conn = _conn(config)
    pack_id = _pack_id(conn, folder)
    _again(conn, pack_id)
    assert library_db.get_pack_cover(conn, pack_id)["source"] == covers.COVER_SOURCE_ONLY_IMAGE

    _jpeg(folder / "a.jpg", colour=(9, 9, 9))
    reading = _again(conn, pack_id)

    cover = library_db.get_pack_cover(conn, pack_id)
    assert (cover["relative_path"], cover["source"]) == ("a.jpg", covers.COVER_SOURCE_FIRST_IMAGE)
    assert "Its cover is now “a.jpg”." in reading.summary()

    (folder / "a.jpg").unlink()
    (folder / "b.jpg").unlink()
    reading = _again(conn, pack_id)
    assert library_db.get_pack_cover(conn, pack_id) is None
    assert reading.summary() == "Read again. 2 files are missing. “a.jpg” is no longer its cover."


def test_models_added_removed_changed_and_moved_are_counted_and_each_keeps_its_row(config):
    folder = _pack(config, "Mech", {"a.stl": b"a" * 100, "b.stl": b"b" * 100, "parts/c.stl": b"c" * 100})
    _read(config)
    conn = _conn(config)
    pack_id = _pack_id(conn, folder)
    _again(conn, pack_id)
    ids = {row["relative_path"]: row["id"] for row in library_db.list_models(conn, pack_id)}

    (folder / "a.stl").unlink()
    (folder / "b.stl").write_bytes(b"b" * 150)
    (folder / "parts" / "c.stl").rename(folder / "c.stl")
    (folder / "d.stl").write_bytes(b"d" * 100)
    reading = _again(conn, pack_id)

    after = {row["relative_path"]: row["id"] for row in library_db.list_models(conn, pack_id)}
    assert set(after) == {"b.stl", "c.stl", "d.stl"}
    assert after["b.stl"] == ids["b.stl"] and after["c.stl"] == ids["parts/c.stl"]
    assert (reading.models_added, reading.models_removed, reading.models_changed, reading.models_moved) == (1, 1, 1, 1)
    # A row moved inside the pack has a new path too, so the new files
    # are counted and not named.
    assert reading.summary() == (
        "Read again. 1 file is new since the last reading. 1 file is missing and 1 changed. "
        "1 model added, 1 removed, 1 changed and 1 moved inside the pack."
    )


def test_a_cover_chosen_by_hand_stays_and_is_drawn_again_when_its_file_changes(config):
    folder = _pack(config, "Bust", _models())
    _jpeg(folder / "front.jpg", colour=(10, 10, 10))
    _jpeg(folder / "side.jpg", colour=(20, 20, 20))
    _read(config)
    conn = _conn(config)
    pack_id = _pack_id(conn, folder)
    _again(conn, pack_id)
    library_db.set_pack_cover(conn, pack_id, "side.jpg", covers.COVER_SOURCE_ADMIN, covers.sha1_of(folder / "side.jpg"))
    covers.render_and_record(conn, pack_id, folder)
    drawn = library_db.get_pack_cover_data(conn, pack_id)

    _jpeg(folder / "side.jpg", colour=(250, 250, 250))
    _jpeg(folder / "a first.jpg", colour=(30, 30, 30))
    reading = _again(conn, pack_id)

    cover = library_db.get_pack_cover(conn, pack_id)
    assert (cover["relative_path"], cover["source"]) == ("side.jpg", covers.COVER_SOURCE_ADMIN)
    assert cover["source_sha1"] == covers.sha1_of(folder / "side.jpg")
    assert library_db.get_pack_cover_data(conn, pack_id) not in (None, drawn)
    assert "The cover chosen by hand, “side.jpg”, has changed and is drawn again." in reading.summary()
    assert "Its cover is now" not in reading.summary()


def test_a_cover_chosen_by_hand_whose_file_is_gone_is_kept_and_said(config):
    folder = _pack(config, "Bust", _models())
    _jpeg(folder / "side.jpg")
    _jpeg(folder / "front.jpg", colour=(1, 1, 1))
    _read(config)
    conn = _conn(config)
    pack_id = _pack_id(conn, folder)
    _again(conn, pack_id)
    library_db.set_pack_cover(conn, pack_id, "side.jpg", covers.COVER_SOURCE_ADMIN, covers.sha1_of(folder / "side.jpg"))

    (folder / "side.jpg").unlink()
    reading = _again(conn, pack_id)

    assert library_db.get_pack_cover(conn, pack_id)["source"] == covers.COVER_SOURCE_ADMIN
    assert reading.summary() == (
        "Read again. 1 file is missing. The cover chosen by hand, “side.jpg”, is no longer in its folder."
    )


def _video_chosen_by_hand(config, make_video):
    folder = _pack(config, "Bust", _models())
    _jpeg(folder / "front.jpg")
    make_video(folder / "Renders" / "turntable.mp4")
    _read(config)
    conn = _conn(config)
    pack_id = _pack_id(conn, folder)
    _again(conn, pack_id)
    video = folder / "Renders" / "turntable.mp4"
    poster, drawn = covers.draw_video_cover(folder, "Renders/turntable.mp4")
    library_db.set_pack_cover(
        conn, pack_id, poster, covers.COVER_SOURCE_ADMIN, covers.sha1_of(video), video_path="Renders/turntable.mp4"
    )
    library_db.record_pack_cover_thumbnail(conn, pack_id, drawn.image)
    return conn, folder, pack_id


def test_a_video_chosen_by_hand_stays_its_video_and_is_not_drawn_again(config, make_video):
    """Read by its poster, the hash never matched the video's, and the
    redraw after every reading dropped the video."""
    conn, _folder, pack_id = _video_chosen_by_hand(config, make_video)
    drawn = library_db.get_pack_cover_data(conn, pack_id)

    reading = _again(conn, pack_id)

    cover = library_db.get_pack_cover(conn, pack_id)
    assert (cover["video_path"], cover["source"]) == ("Renders/turntable.mp4", covers.COVER_SOURCE_ADMIN)
    assert library_db.get_pack_cover_data(conn, pack_id) == drawn
    assert reading.summary() == "Read again: nothing has changed since the last reading."
    conn.close()


def test_a_video_chosen_by_hand_is_drawn_again_from_the_video_when_it_changes(config, make_video):
    conn, folder, pack_id = _video_chosen_by_hand(config, make_video)
    drawn = library_db.get_pack_cover_data(conn, pack_id)

    make_video(folder / "Renders" / "turntable.mp4", size=96)
    reading = _again(conn, pack_id)

    cover = library_db.get_pack_cover(conn, pack_id)
    assert cover["video_path"] == "Renders/turntable.mp4"
    assert cover["relative_path"] == "_img_/Renders/turntable.poster.jpg"
    assert cover["source_sha1"] == covers.sha1_of(folder / "Renders" / "turntable.mp4")
    assert library_db.get_pack_cover_data(conn, pack_id) not in (None, drawn)
    with Image.open(folder / "_img_" / "Renders" / "turntable.poster.jpg") as poster:
        assert poster.size == (96, 96)
    assert "The cover chosen by hand, “Renders/turntable.mp4”, has changed and is drawn again." in reading.summary()
    conn.close()


def test_a_video_chosen_by_hand_whose_video_is_gone_is_kept_and_said(config, make_video):
    conn, folder, pack_id = _video_chosen_by_hand(config, make_video)

    (folder / "Renders" / "turntable.mp4").unlink()
    reading = _again(conn, pack_id)

    assert library_db.get_pack_cover(conn, pack_id)["video_path"] == "Renders/turntable.mp4"
    assert "The cover chosen by hand, “Renders/turntable.mp4”, is no longer in its folder." in reading.summary()
    conn.close()


def test_nothing_changed_says_so(golden_ark):
    conn, bare, _ = golden_ark
    assert _again(conn, _pack_id(conn, bare)).summary() == "Read again: nothing has changed since the last reading."


def test_a_pack_marked_gone_and_found_is_unmarked(golden_ark):
    conn, bare, _ = golden_ark
    pack_id = _pack_id(conn, bare)
    library_db.record_missing_packs(conn, (pack_id,), ())
    _again(conn, pack_id)
    assert library_db.get_pack(conn, pack_id)["missing_since"] is None


def test_a_folder_that_is_not_there_is_refused_and_the_pack_is_marked_gone(golden_ark):
    """Marked as a reading of the library marks it, and keeping everything
    it has."""
    conn, bare, twin = golden_ark
    pack_id = _pack_id(conn, bare)
    shutil.rmtree(bare)
    with pytest.raises(ReadAgainRefused, match="Its folder is not there anymore. Refresh library finds out"):
        _again(conn, pack_id)
    assert len(library_db.list_models(conn, pack_id)) == 3
    since = library_db.get_pack(conn, pack_id)["missing_since"]
    assert since is not None
    assert library_db.get_pack(conn, _pack_id(conn, twin))["missing_since"] is None

    # Pressed again, it keeps the moment it was first noticed.
    with pytest.raises(ReadAgainRefused):
        _again(conn, pack_id)
    assert library_db.get_pack(conn, pack_id)["missing_since"] == since


def test_a_pack_out_of_reach_with_its_library_is_not_marked_gone(golden_ark):
    """A share that dropped out leaves an empty folder: every pack's own
    is absent, and none is gone."""
    conn, bare, _ = golden_ark
    pack_id = _pack_id(conn, bare)
    root = library_folders.folder_of(conn, library_db.get_pack(conn, pack_id)).path
    root.rename(root.with_name("elsewhere"))
    root.mkdir()
    with pytest.raises(ReadAgainRefused, match="Its folder is not there anymore"):
        _again(conn, pack_id)
    assert library_db.get_pack(conn, pack_id)["missing_since"] is None


# --- the button ---


# --- a folder moved into the pack by hand -------------------


def _two_packs(config, *, moved: bool):
    """A, holding sword/ with a favourited, drawn model, and B; a user
    moves A/sword into B by hand, or deletes it. Both packs read and
    indexed first, as a library's are."""
    sword = {"sword/blade.stl": b"solid blade" * 40, "sword/hilt.stl": b"solid hilt" * 40}
    a = _pack(config, "A", {"a.stl": b"solid a" * 40, **sword})
    b = _pack(config, "B", {"b.stl": b"solid b" * 40})
    _read(config)
    conn = _conn(config)
    a_id, b_id = _pack_id(conn, a), _pack_id(conn, b)
    _again(conn, a_id)
    _again(conn, b_id)
    blade = _ids(conn, a_id)["sword/blade.stl"]
    owner = library_db.add_user(conn, "owner", role="admin")
    library_db.add_mark(conn, owner, "favorite", model_id=blade)
    library_db.record_thumbnail(conn, blade, b"webp")
    if moved:
        shutil.move(str(a / "sword"), str(b / "sword"))
    else:
        shutil.rmtree(a / "sword")
    return conn, a_id, b_id, b, blade


def _ids(conn, pack_id):
    return {m["relative_path"]: m["id"] for m in library_db.list_models(conn, pack_id)}


def _kept_with(conn, model_id):
    """(marks, thumbnails) still on the row."""
    marks = conn.execute("SELECT COUNT(*) FROM user_marks WHERE model_id = ?", (model_id,)).fetchone()[0]
    thumbs = conn.execute("SELECT COUNT(*) FROM images.thumbnails WHERE model_id = ?", (model_id,)).fetchone()[0]
    return marks, thumbs


def test_read_again_on_the_pack_a_folder_was_moved_into_carries_it_and_the_reading_after_deletes_nothing(config):
    conn, a_id, b_id, _b, blade = _two_packs(config, moved=True)

    reading = _again(conn, b_id)

    assert _ids(conn, b_id)["sword/blade.stl"] == blade and _kept_with(conn, blade) == (1, 1)
    assert reading.models_added == 0 and len(reading.folders_carried_in) == 1
    assert reading.folders_carried_in[0].endswith("A/sword -> " + reading.folders_carried_in[0].split(" -> ")[1])
    assert "A folder moved here by hand keeps its models: " in reading.summary()
    assert set(_ids(conn, a_id)) == {"a.stl"}
    result = reconcile_library(config)
    assert (result.models_removed, result.models_added, result.folders_carried_in) == (0, 0, [])
    assert _ids(conn, b_id)["sword/blade.stl"] == blade and _kept_with(conn, blade) == (1, 1)
    conn.close()


def test_read_again_on_the_pack_a_folder_left_keeps_its_rows_for_the_reading_to_carry(config):
    conn, a_id, b_id, _b, blade = _two_packs(config, moved=True)

    reading = _again(conn, a_id)

    assert (reading.models_removed, reading.models_held) == (0, 2)
    assert "2 models under a folder missing from the pack are kept until the library is read" in reading.summary()
    assert _ids(conn, a_id)["sword/blade.stl"] == blade and _kept_with(conn, blade) == (1, 1)
    result = reconcile_library(config)
    assert len(result.folders_carried_in) == 1 and result.models_removed == 0
    assert _ids(conn, b_id)["sword/blade.stl"] == blade and _kept_with(conn, blade) == (1, 1)
    assert set(_ids(conn, a_id)) == {"a.stl"}
    conn.close()


def test_read_again_on_a_pack_whose_folder_was_deleted_keeps_its_rows_and_the_reading_lets_them_go(config):
    conn, a_id, _b_id, _b, blade = _two_packs(config, moved=False)

    reading = _again(conn, a_id)

    assert (reading.models_removed, reading.models_held) == (0, 2)
    assert "sword/blade.stl" in _ids(conn, a_id)
    result = reconcile_library(config)
    assert (result.models_removed, result.folders_carried_in) == (2, [])
    assert set(_ids(conn, a_id)) == {"a.stl"} and _kept_with(conn, blade) == (0, 0)
    conn.close()


def test_refresh_pack_carries_a_folder_moved_into_the_pack_by_hand_too(config):
    """What a run adding to a pack and Process archives call."""
    conn, a_id, b_id, b, blade = _two_packs(config, moved=True)

    result = refresh_pack(conn, b_id, b, load_with_override(Path("/nonexistent")))

    assert len(result.folders_carried_in) == 1 and result.models_added == 0
    assert _ids(conn, b_id)["sword/blade.stl"] == blade and _kept_with(conn, blade) == (1, 1)
    after = reconcile_library(config)
    assert after.models_removed == 0 and _ids(conn, b_id)["sword/blade.stl"] == blade
    assert set(_ids(conn, a_id)) == {"a.stl"}
    conn.close()


def _csrf(html: str) -> str:
    return re.search(r'name="csrf_token" value="([^"]+)"', html).group(1)


@pytest.fixture
def client(config):
    with TestClient(create_app(config)) as c:
        csrf = _csrf(c.get("/setup").text)
        c.post(
            "/setup",
            data={
                "display_name": "owner",
                "password": "testpass123",
                "confirm_password": "testpass123",
                "csrf_token": csrf,
            },
            follow_redirects=False,
        )
        yield c


@pytest.fixture
def seeded(config, client):
    bare = _pack(config, GOLDEN_ARK, _models())
    twin = _pack(config, TARCISIO, _models(f"{NESTED}/"))
    _jpeg(twin / "photo_2022-05-13_17-08-39.jpg")
    _read(config)
    conn = _conn(config)
    ids = _pack_id(conn, bare), _pack_id(conn, twin)
    for pack_id in ids:
        _again(conn, pack_id)
    conn.close()
    return bare, twin, *ids


def _press(client, pack_id, **fields):
    csrf = _csrf(client.get(f"/packs/{pack_id}").text)
    return client.post(f"/packs/{pack_id}/read-again", data={"csrf_token": csrf, **fields}, follow_redirects=False)


def test_the_pack_page_offers_it_to_an_admin_and_says_what_was_found(client, seeded):
    bare, twin, bare_id, _ = seeded
    page = client.get(f"/packs/{bare_id}").text
    assert f'action="/packs/{bare_id}/read-again"' in page and 'data-pending-label="Reading…"' in page
    shutil.copyfile(twin / "photo_2022-05-13_17-08-39.jpg", bare / "Galius Thunderhorn On Chickenleg.jpg")

    response = _press(client, bare_id)

    assert response.status_code == 303
    target = urlsplit(response.headers["location"])
    assert target.path == f"/packs/{bare_id}"
    notice = said_by(response)["notice"]
    assert notice.startswith("Read again. New since the last reading: “Galius Thunderhorn On Chickenleg.jpg”.")
    page = client.get(response.headers["location"]).text
    assert 'class="job-busy" role="status"' in page and "it can be chosen by hand." in page


def test_choose_cover_offers_it_and_goes_back_to_itself_listing_the_picture(client, seeded):
    bare, twin, bare_id, _ = seeded
    picker = client.get(f"/packs/{bare_id}/cover/choose").text
    assert f'action="/packs/{bare_id}/read-again"' in picker and 'name="to" value="cover"' in picker
    assert "Galius Thunderhorn On Chickenleg.jpg" not in picker
    shutil.copyfile(twin / "photo_2022-05-13_17-08-39.jpg", bare / "Galius Thunderhorn On Chickenleg.jpg")

    response = _press(client, bare_id, to="cover")

    assert urlsplit(response.headers["location"]).path == f"/packs/{bare_id}/cover/choose"
    picker = client.get(response.headers["location"]).text
    assert "Galius Thunderhorn On Chickenleg.jpg" in picker
    assert "it can be chosen by hand." in picker


def test_a_walk_through_the_picker_carries_on_where_it_was(client, seeded):
    _, _, bare_id, twin_id = seeded
    response = _press(client, bare_id, to="cover", queue=str(twin_id), qtotal="2", back="/packs")
    query = parse_qs(urlsplit(response.headers["location"]).query)
    assert (query["queue"], query["qtotal"], query["back"]) == ([str(twin_id)], ["2"], ["/packs"])


def test_it_is_refused_while_the_library_is_held(client, seeded):
    bare, twin, bare_id, _ = seeded
    shutil.copyfile(twin / "photo_2022-05-13_17-08-39.jpg", bare / "new.jpg")
    lock = client.app.state.library_lock
    assert lock.take(lib_lock.FOLDER_COMPACTION, 1) is None
    try:
        response = _press(client, bare_id)
    finally:
        lock.release(lib_lock.FOLDER_COMPACTION, 1)
    error = said_by(response)["error"]
    assert error == lib_lock.busy_message(lib_lock.FOLDER_COMPACTION)
    conn = library_db.connect(client.app.state.config.config_path)
    try:
        assert "new.jpg" not in library_db.pack_file_stamps(conn, bare_id)
    finally:
        conn.close()


def test_it_is_refused_for_a_library_that_is_not_there(client, config, seeded):
    _, _, bare_id, _ = seeded
    csrf = _csrf(client.get(f"/packs/{bare_id}").text)
    shutil.rmtree(config.stl_out_path)
    config.stl_out_path.mkdir()
    response = client.post(f"/packs/{bare_id}/read-again", data={"csrf_token": csrf}, follow_redirects=False)
    error = said_by(response)["error"]
    assert error.startswith("“stl_out” is not there (") and error.endswith("so nothing in it is read.")


def test_a_viewer_cannot(client, config, seeded):
    _, _, bare_id, _ = seeded
    csrf = _csrf(client.get(f"/packs/{bare_id}").text)
    conn = library_db.connect(config.config_path)
    user_id = library_db.add_user(conn, "viewer", role="viewer")
    library_db.set_user_password_hash(conn, user_id, hash_password("testpass123"))
    conn.close()
    client.cookies.delete("omnichest_session")
    login_csrf = _csrf(client.get("/login").text)
    client.post(
        "/login",
        data={"display_name": "viewer", "password": "testpass123", "csrf_token": login_csrf},
        follow_redirects=False,
    )
    page = client.get(f"/packs/{bare_id}").text
    assert "read-again" not in page
    response = client.post(f"/packs/{bare_id}/read-again", data={"csrf_token": csrf}, follow_redirects=False)
    assert response.status_code in (403, 404)



def test_a_whole_reading_leaves_the_other_pack_its_cover_once_the_picture_is_chosen_by_hand(config, golden_ark):
    """A pack whose cover an admin chose still makes an automatic pick at
    every reading, and that pick must not count towards the vendor-logo
    rule - or choosing a picture by hand would take the twin's cover off
    at the next reading."""
    conn, bare, twin = golden_ark
    bare_id, twin_id = _pack_id(conn, bare), _pack_id(conn, twin)
    picture = bare / "Galius Thunderhorn On Chickenleg.jpg"
    shutil.copyfile(twin / "photo_2022-05-13_17-08-39.jpg", picture)
    _again(conn, bare_id)
    library_db.set_pack_cover(conn, bare_id, picture.name, covers.COVER_SOURCE_ADMIN, covers.sha1_of(picture))

    result = reconcile_library(config)

    assert result.covers_swept == 0
    assert library_db.get_pack_cover(conn, twin_id)["relative_path"] == "photo_2022-05-13_17-08-39.jpg"
    assert library_db.get_pack_cover(conn, bare_id)["source"] == covers.COVER_SOURCE_ADMIN


# --- what it hands the thumbnails ---


@pytest.fixture
def drawn_pack(config):
    """A pack read and indexed whose three models are drawn, before a
    3MF is put in it by hand."""
    folder = _pack(config, "Stitch", _models())
    _read(config)
    conn = _conn(config)
    pack_id = _pack_id(conn, folder)
    _again(conn, pack_id)
    for (model_id,) in conn.execute("SELECT id FROM models WHERE pack_id = ?", (pack_id,)).fetchall():
        library_db.record_thumbnail(conn, model_id, b"drawn")
    conn.close()
    return folder, pack_id


@pytest.fixture
def started(monkeypatch):
    """Stands in for the backfill: what it was asked, and what it says."""
    calls: list[int] = []
    answer = {"handed": routes_admin_jobs.THUMBNAILS_STARTED}

    def start(config, jobs):
        calls.append(1)
        return answer["handed"]

    monkeypatch.setattr(routes_admin_jobs, "start_thumbnail_backfill", start)
    return calls, answer


def _drawing_client(config, *, render_after_run=True):
    client = TestClient(create_app(dataclasses.replace(config, render_after_run=render_after_run)))
    client.__enter__()
    csrf = _csrf(client.get("/setup").text)
    client.post(
        "/setup",
        data={
            "display_name": "owner",
            "password": "testpass123",
            "confirm_password": "testpass123",
            "csrf_token": csrf,
        },
        follow_redirects=False,
    )
    return client


def _said(client, pack_id) -> str:
    response = _press(client, pack_id)
    page = client.get(response.headers["location"]).text
    return html.unescape(re.search(r'<p class="job-busy" role="status">([^<]*)</p>', page).group(1))


def test_a_model_put_in_by_hand_is_handed_to_the_thumbnails_and_the_page_says_so(config, drawn_pack, started):
    """`walrus-flat-back_AMS.3mf` put in a pack was read, and drawn by
    nobody until thumbnails were started by hand."""
    folder, pack_id = drawn_pack
    calls, _ = started
    (folder / "Tail.stl").write_bytes(b"solid Tail" * 40)
    client = _drawing_client(config)
    try:
        said = _said(client, pack_id)
    finally:
        client.__exit__(None, None, None)
    assert said == "Read again. New since the last reading: “Tail.stl”. 1 model added. Drawing 1 thumbnail."
    assert calls == [1]


def test_a_changed_model_is_drawn_again_too(config, drawn_pack, started):
    folder, pack_id = drawn_pack
    calls, _ = started
    (folder / "Head.stl").write_bytes(b"solid Head, again" * 40)
    client = _drawing_client(config)
    try:
        said = _said(client, pack_id)
    finally:
        client.__exit__(None, None, None)
    assert said.endswith("1 model changed. Drawing 1 thumbnail.")
    assert calls == [1]


def test_nothing_to_draw_hands_nothing_and_says_nothing_of_thumbnails(config, drawn_pack, started):
    _, pack_id = drawn_pack
    calls, _ = started
    client = _drawing_client(config)
    try:
        said = _said(client, pack_id)
    finally:
        client.__exit__(None, None, None)
    assert "thumbnail" not in said
    assert calls == []


def test_a_running_backfill_reaches_them_in_turn(config, drawn_pack, started):
    folder, pack_id = drawn_pack
    calls, answer = started
    answer["handed"] = routes_admin_jobs.THUMBNAILS_RUNNING
    (folder / "Tail.stl").write_bytes(b"solid Tail" * 40)
    (folder / "Wing.stl").write_bytes(b"solid Wing" * 40)
    client = _drawing_client(config)
    try:
        said = _said(client, pack_id)
    finally:
        client.__exit__(None, None, None)
    assert said.endswith("2 thumbnails to draw: thumbnails are already running and reach them in turn.")


def test_a_paused_library_stays_paused(config, drawn_pack, started):
    """A Pause holds against any starter but its own library's Start."""
    folder, pack_id = drawn_pack
    calls, _ = started
    (folder / "Tail.stl").write_bytes(b"solid Tail" * 40)
    client = _drawing_client(config)
    try:
        conn = _conn(config)
        library = library_folders.library_of(conn, library_db.get_pack(conn, pack_id))
        library_folders.hold_thumbnails(conn, library, user_id=None)
        conn.close()
        said = _said(client, pack_id)
    finally:
        client.__exit__(None, None, None)
    assert said.endswith("1 thumbnail waits: this library's thumbnails are paused.")
    assert calls == []


def test_with_rendering_after_a_run_off_it_waits_and_says_why(config, drawn_pack, started):
    folder, pack_id = drawn_pack
    calls, _ = started
    (folder / "Tail.stl").write_bytes(b"solid Tail" * 40)
    client = _drawing_client(config, render_after_run=False)
    try:
        said = _said(client, pack_id)
    finally:
        client.__exit__(None, None, None)
    assert said.endswith("1 thumbnail waits: rendering after a run is off in Settings.")
    assert calls == []


def test_a_model_refused_for_its_size_is_not_counted_until_its_file_changes(config, drawn_pack):
    """Every pass refuses it again without reading it: Read again would
    promise a drawing that never comes."""
    folder, pack_id = drawn_pack
    conn = _conn(config)
    exts = ("stl",)
    head = conn.execute(
        "SELECT id FROM models WHERE pack_id = ? AND relative_path = 'Head.stl'", (pack_id,)
    ).fetchone()[0]
    conn.execute("DELETE FROM images.thumbnails WHERE model_id = ?", (head,))
    conn.commit()
    assert len(library_db.pack_models_to_draw(conn, pack_id, exts, drawing=3)) == 1
    library_db.record_thumbnail_failure(conn, head, "too_large", "over the render limit", drawing=3)
    assert len(library_db.pack_models_to_draw(conn, pack_id, exts, drawing=3)) == 0
    (folder / "Head.stl").write_bytes(b"solid Head, smaller" * 4)
    _again(conn, pack_id)
    assert len(library_db.pack_models_to_draw(conn, pack_id, exts, drawing=3)) == 1
    conn.close()

