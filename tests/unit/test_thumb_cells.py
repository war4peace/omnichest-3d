"""A model's thumbnail cell on the pack page asks for itself while the
thumbnails running now will draw it, and shows the picture once it is
stored (a 3MF Read again handed over was drawn, and its row went on
showing no picture until the page was loaded again)."""

from __future__ import annotations

import re
import threading

import pytest
from fastapi.testclient import TestClient

from tests.unit.test_read_pack_again import _again, _config, _conn, _csrf, _models, _pack, _pack_id, _read
from omnichest3d import library_db, library_folders
from omnichest3d.webui.app import create_app


@pytest.fixture
def config(tmp_path):
    (tmp_path / "config").mkdir()
    return _config(tmp_path)


@pytest.fixture
def pack(config):
    """Three models read, two of them drawn: Base still to draw."""
    folder = _pack(config, "Stitch", _models())
    _read(config)
    conn = _conn(config)
    pack_id = _pack_id(conn, folder)
    _again(conn, pack_id)
    ids = dict(conn.execute("SELECT relative_path, id FROM models WHERE pack_id = ?", (pack_id,)).fetchall())
    for name in ("Head.stl", "Saddle.stl"):
        library_db.record_thumbnail(conn, ids[name], b"drawn")
    conn.close()
    return pack_id, ids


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
def running(client):
    """The thumbnail slot holding a job until the test lets it go, as a
    backfill drawing is."""
    release = threading.Event()
    jobs = client.app.state.thumbnail_backfill_jobs
    assert jobs.start("thumbnail_backfill", lambda cancel: release.wait(30) and "done")
    yield
    release.set()
    while jobs.current is not None and jobs.current.status == "running":
        release.wait(0.05)


def _cell(page: str, model_id: int) -> str:
    """The thumbnail cell of the row `model_id`."""
    row = re.search(rf'<tr id="model-{model_id}".*?</tr>', page, re.S).group(0)
    return re.search(r'<td class="thumb-cell".*?</td>', row, re.S).group(0)


def _asks(cell: str) -> bool:
    return "hx-get=" in cell


def test_while_the_thumbnails_run_a_model_still_to_draw_asks_for_itself(client, pack, running):
    pack_id, ids = pack
    page = client.get(f"/packs/{pack_id}").text

    waiting = _cell(page, ids["Base.stl"])
    assert _asks(waiting) and f'hx-get="/packs/{pack_id}/models/{ids["Base.stl"]}/thumb"' in waiting
    assert f'id="thumb-{ids["Base.stl"]}"' in waiting and 'class="no-thumb"' in waiting
    assert not _asks(_cell(page, ids["Head.stl"]))


def test_with_no_thumbnails_running_nothing_asks(client, pack):
    pack_id, ids = pack
    page = client.get(f"/packs/{pack_id}").text

    assert not _asks(_cell(page, ids["Base.stl"]))


def test_a_paused_library_asks_nothing_though_another_is_drawn(client, config, pack, running):
    """A running backfill never reaches a paused library's models: a
    cell would ask for hours."""
    pack_id, ids = pack
    conn = _conn(config)
    library = library_folders.library_of(conn, library_db.get_pack(conn, pack_id))
    library_folders.hold_thumbnails(conn, library, user_id=None)
    conn.close()

    assert not _asks(_cell(client.get(f"/packs/{pack_id}").text, ids["Base.stl"]))


def test_the_cell_answers_with_the_picture_once_it_is_stored_and_asks_no_more(client, config, pack, running):
    pack_id, ids = pack
    url = f"/packs/{pack_id}/models/{ids['Base.stl']}/thumb"

    before = client.get(url).text
    assert _asks(before) and 'class="no-thumb"' in before

    conn = _conn(config)
    library_db.record_thumbnail(conn, ids["Base.stl"], b"drawn")
    conn.close()
    after = client.get(url).text

    assert f'id="thumb-{ids["Base.stl"]}"' in after and not _asks(after)
    assert f'<img src="/thumbnails/{ids["Base.stl"]}?v=' in after


def test_a_drawing_that_failed_ends_the_asking_with_the_placeholder(client, config, pack, running):
    pack_id, ids = pack
    conn = _conn(config)
    library_db.record_thumbnail_failure(conn, ids["Base.stl"], "render_error", "it broke", drawing=3)
    conn.close()

    answer = client.get(f"/packs/{pack_id}/models/{ids['Base.stl']}/thumb").text

    assert 'class="no-thumb"' in answer and not _asks(answer)


def test_a_model_of_another_pack_is_not_answered(client, config, pack):
    pack_id, ids = pack
    other = _pack(config, "Other", {"Lone.stl": b"solid Lone" * 40})
    _read(config)
    conn = _conn(config)
    other_id = _pack_id(conn, other)
    conn.close()

    assert client.get(f"/packs/{other_id}/models/{ids['Base.stl']}/thumb").status_code == 404
