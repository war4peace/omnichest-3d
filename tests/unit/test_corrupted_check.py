"""Checking what was drawn before: *Check them* on the Libraries page reads
once each of a library's STLs, OBJs and 3MFs drawn before files were
checked, in a stoppable job in the import's slot, and lets go of the
thumbnails drawn wrong so the backfill draws them again. A one-off check
job."""

from __future__ import annotations

import sqlite3
import threading
import time

import pytest

from tests.unit.test_corrupted_marks import _client, _flat
from tests.unit.test_import_review import _import
from tests.unit.test_integrity import _3mf_without_picture, _binary, _records
from tests.unit.test_library_walks import _config, _conn
from tests.unit.test_rendering import _facet_text, _scrambled, _sound_cube, _text_stl, _write_records
from omnichest3d import library_db
from omnichest3d.execution import model_checks
from omnichest3d.execution.model_checks import DRAWN_RIGHT_SINCE, CheckRefused, check_drawn_models
from omnichest3d.execution.reconcile import reconcile_library
from omnichest3d.rendering import integrity
from omnichest3d.rendering.integrity import CUT_SHORT, DAMAGED, EMPTY, SOUND
from omnichest3d.rendering.model_reading import read_model
from omnichest3d.rendering.obj_thumbnail import render_obj_thumbnail
from omnichest3d.rendering.stl_thumbnail import render_stl_thumbnail
from omnichest3d.rendering.threemf_thumbnail import render_3mf_thumbnail
from omnichest3d.webui.job_payloads import ForLibrary

STL_LIB = 1
BEFORE = "2026-10-01T10:00:00+00:00"
AFTER = "2026-10-30T10:00:00+00:00"
assert BEFORE < DRAWN_RIGHT_SINCE < AFTER


# --- what is read of a file ----------------------------------------------


def _past_the_count(path, tail=b""):
    """`PreSupported_FDM_PackSaddle_Tail_Trunk.stl`'s shape: sound
    triangles, a header counting a twentieth of them."""
    vectors, normals = _sound_cube(10)
    return _binary(path, _records(vectors, normals) + tail, len(vectors) // 20)


def test_a_binary_stl_counted_short_is_read_past_its_count(tmp_path):
    path = _past_the_count(tmp_path / "Howdah.stl")

    reading = read_model(str(path), "stl")

    assert reading.verdict == SOUND and reading.past_count and not reading.several_solids


def test_damage_past_the_count_is_judged_as_the_backfill_draws_it(tmp_path):
    """Its reader reads every record when those past the count are
    believable, and the backfill judges all it read: the reading judge
    did too little, judging the count alone."""
    vectors, normals = _sound_cube(10)
    # A corner flung, as damage flings one: two whole triangles 10 km out
    # are a model drawn big's.
    flung = vectors[:2].copy()
    flung[:, 0] += 1e7
    wild = _records(flung, normals[:2])
    path = _past_the_count(tmp_path / "Howdah.stl", wild)

    drawn = render_stl_thumbnail(path, 64).verdict
    with path.open("rb") as handle:
        alone = integrity.judge_stl_file(handle, path.stat().st_size, handle.read(4096))

    assert drawn.kind == alone.kind == DAMAGED
    assert read_model(str(path), "stl").verdict == alone


def test_a_count_short_of_records_that_are_something_else_is_no_past_count(tmp_path):
    """`C-001.stl`: a binary STL with a text one after it. Its reader
    keeps the count, and so does the check."""
    vectors, normals = _sound_cube()
    path = _binary(tmp_path / "C-001.stl", _records(vectors, normals) + _scrambled(400), len(vectors))

    assert not read_model(str(path), "stl").past_count


def test_a_text_stl_holding_several_solids_says_so(tmp_path):
    """`ARMOUR 2.stl`: numpy-stl drew its first solid."""
    vectors, normals = _sound_cube()
    one = _text_stl(tmp_path / "one.stl", _facet_text(vectors, normals))
    two = _text_stl(tmp_path / "two.stl", _facet_text(vectors[:6], normals[:6]), _facet_text(vectors[6:], normals[6:]))

    assert not read_model(str(one), "stl").several_solids
    assert read_model(str(two), "stl").several_solids
    assert read_model(str(two), "stl").verdict == SOUND


@pytest.mark.parametrize(
    "build",
    [
        "sound_binary",
        "damaged_binary",
        "cut_short_binary",
        "empty_binary",
        "cut_short_text",
        "sound_obj",
        "cut_short_obj",
        "sound_3mf",
        "cut_short_3mf",
    ],
)
def test_a_file_is_judged_as_its_renderer_judges_it(tmp_path, build):
    vectors, normals = _sound_cube()
    if build == "sound_binary":
        path, ext = tmp_path / "a.stl", "stl"
        _write_records(path, vectors, normals)
    elif build == "damaged_binary":
        path, ext = tmp_path / "a.stl", "stl"
        _write_records(path, vectors, normals, _scrambled(400))
    elif build == "cut_short_binary":
        path, ext = _binary(tmp_path / "a.stl", _records(vectors, normals), 300), "stl"
    elif build == "empty_binary":
        path, ext = _binary(tmp_path / "a.stl", b"", 0), "stl"
    elif build == "cut_short_text":
        path, ext = tmp_path / "a.stl", "stl"
        path.write_bytes(b"solid x\r\n" + b"".join(_facet_text(vectors, normals))[:-40])
    elif build == "sound_obj":
        path, ext = tmp_path / "a.obj", "obj"
        path.write_text("v 0 0 0\nv 1 0 0\nv 0 1 0\nf 1 2 3\n")
    elif build == "cut_short_obj":
        path, ext = tmp_path / "a.obj", "obj"
        path.write_text("v 0 0 0\nv 1 0 0\nv 0 1 0\nf 1 2 3\nv 1532.1733 1127.")
    elif build == "sound_3mf":
        path, ext = _3mf_without_picture(tmp_path / "a.3mf"), "3mf"
    else:
        path, ext = _3mf_without_picture(tmp_path / "a.3mf"), "3mf"
        path.write_bytes(path.read_bytes()[:-30])
    render = {"stl": render_stl_thumbnail, "obj": render_obj_thumbnail, "3mf": render_3mf_thumbnail}[ext]

    drawn = render(path, 64).verdict
    read = read_model(str(path), ext).verdict

    assert read is not None
    assert read.kind == drawn.kind
    expected = {
        "damaged_binary": DAMAGED,
        "cut_short_binary": CUT_SHORT,
        "empty_binary": EMPTY,
        "cut_short_text": CUT_SHORT,
        "cut_short_obj": CUT_SHORT,
        "cut_short_3mf": CUT_SHORT,
    }.get(build)
    assert read.kind == expected


def test_a_file_that_is_not_there_is_not_judged(tmp_path):
    for ext in ("stl", "obj", "3mf"):
        assert read_model(str(tmp_path / f"gone.{ext}"), ext).verdict is None


# --- the job ---------------------------------------------------------------


#: name -> what the library holds for it: how it was drawn, and when.
DRAWN = {
    "sound.stl": ("thumbnail", BEFORE),
    "damaged.stl": ("thumbnail", BEFORE),
    "damaged-new.stl": ("thumbnail", AFTER),
    "cut.stl": ("failure", BEFORE),
    "howdah.stl": ("thumbnail", BEFORE),
    "solids.stl": ("thumbnail", BEFORE),
    "model.obj": ("thumbnail", BEFORE),
    "model.3mf": ("thumbnail", BEFORE),
    "undrawn.stl": (None, None),
    "big.fbx": ("thumbnail", BEFORE),
}


def _write_files(pack):
    vectors, normals = _sound_cube()
    _write_records(pack / "sound.stl", vectors, normals)
    _write_records(pack / "damaged.stl", vectors, normals, _scrambled(400))
    _write_records(pack / "damaged-new.stl", vectors, normals, _scrambled(400))
    _binary(pack / "cut.stl", _records(vectors, normals), 300)
    _past_the_count(pack / "howdah.stl")
    _text_stl(pack / "solids.stl", _facet_text(vectors[:6], normals[:6]), _facet_text(vectors[6:], normals[6:]))
    (pack / "model.obj").write_text("v 0 0 0\nv 1 0 0\nv 0 1 0\nf 1 2 3\n")
    _3mf_without_picture(pack / "model.3mf")
    _write_records(pack / "undrawn.stl", vectors, normals, _scrambled(400))
    (pack / "big.fbx").write_bytes(b"Kaydara FBX Binary  \0" + b"\0" * 100)


def _ids(conn) -> dict[str, int]:
    return {
        row[1]: row[0]
        for row in conn.execute(
            "SELECT m.id, m.relative_path FROM models m JOIN packs p ON p.id = m.pack_id WHERE p.folder_id = ?",
            (STL_LIB,),
        )
    }


def _draw(conn, model_id, how, when):
    if how == "thumbnail":
        conn.execute(
            "INSERT OR REPLACE INTO images.thumbnails (model_id, thumbnail_data, generated_at) VALUES (?, ?, ?)",
            (model_id, b"shards", when),
        )
    elif how == "failure":
        conn.execute(
            "INSERT OR REPLACE INTO thumbnail_failures (model_id, reason, detail, attempted_at) VALUES (?, ?, '', ?)",
            (model_id, "unreadable", when),
        )


@pytest.fixture
def library(tmp_path):
    config = _config(tmp_path, "stl_lib")
    pack = tmp_path / "stl_lib" / "Cat" / "Pack"
    pack.mkdir(parents=True)
    _write_files(pack)
    reconcile_library(config, folder_id=None)
    _import(config, STL_LIB)
    conn = _conn(config)
    conn.row_factory = sqlite3.Row
    ids = _ids(conn)
    for name, (how, when) in DRAWN.items():
        _draw(conn, ids[name], how, when)
    conn.commit()
    yield config, conn, ids, pack
    conn.close()


def _verdicts(conn) -> dict[int, tuple[str | None, str]]:
    return {row[0]: (row[1], row[2]) for row in conn.execute("SELECT model_id, kind, detail FROM model_checks")}


def _thumbnailed(conn) -> set[int]:
    return {row[0] for row in conn.execute("SELECT model_id FROM images.thumbnails")}


def test_it_judges_what_was_drawn_and_leaves_the_rest_to_the_backfill(library):
    config, conn, ids, _pack = library

    result = check_drawn_models(config, STL_LIB, in_process=True)

    verdicts = _verdicts(conn)
    judged = {name for name, model_id in ids.items() if model_id in verdicts}
    # Drawn or attempted, of the formats the rule judges: never the one
    # the backfill has yet to draw, nor an FBX.
    assert judged == {"sound.stl", "damaged.stl", "damaged-new.stl", "cut.stl", "howdah.stl", "solids.stl",
                      "model.obj", "model.3mf"}
    assert verdicts[ids["damaged.stl"]][0] == DAMAGED
    assert verdicts[ids["cut.stl"]][0] == CUT_SHORT
    assert verdicts[ids["sound.stl"]] == (None, "")
    assert result.finished and result.total == result.visited == 8
    assert result.corrupted == 3 and len(result.corrupted_packs) == 1
    assert model_checks.to_check(conn, STL_LIB) == 0


def test_a_thumbnail_drawn_wrong_is_let_go_and_the_verdict_kept(library):
    """Drawn before the fixes went live: shards of a damaged file, part of
    one counted short, the first of several solids. Each is let go; the
    sound ones' previews to be written over, the damaged one's not - a
    corrupted model gets no preview. One drawn since, or of a sound file,
    is kept."""
    config, conn, ids, _pack = library

    result = check_drawn_models(config, STL_LIB, in_process=True)

    kept = _thumbnailed(conn)
    let_go = {name for name, (how, _when) in DRAWN.items() if how == "thumbnail" and ids[name] not in kept}
    assert let_go == {"damaged.stl", "howdah.stl", "solids.stl"}
    assert result.redrawn == 3
    stale = dict(conn.execute("SELECT id, preview_stale FROM models").fetchall())
    assert stale[ids["howdah.stl"]] == 1 and stale[ids["solids.stl"]] == 1
    assert stale[ids["damaged.stl"]] == 0 and stale[ids["sound.stl"]] == 0
    assert _verdicts(conn)[ids["damaged.stl"]][0] == DAMAGED
    # Which the backfill now finds owed.
    owed = {row["id"] for row in library_db.list_models_missing_thumbnails(conn, ("stl",))}
    assert {ids["damaged.stl"], ids["howdah.stl"], ids["solids.stl"]} <= owed
    assert "3 thumbnails were drawn wrong and will be drawn again." in result.summary()


def test_one_the_3d_view_judged_is_let_go_unread(library):
    """The 3D view judges a binary STL with no verdict on its first
    opening and draws nothing: its old thumbnail is let go all the same,
    and the file is not read again."""
    config, conn, ids, pack = library
    library_db.record_check(conn, ids["damaged.stl"], (DAMAGED, "48 of its 448 triangles are sound"))
    conn.commit()
    (pack / "damaged.stl").unlink()

    result = check_drawn_models(config, STL_LIB, in_process=True)

    assert ids["damaged.stl"] not in _thumbnailed(conn)
    assert result.gone == 0 and result.total == 7


def test_stopped_it_keeps_what_it_read_and_the_next_press_reads_the_rest(library):
    config, conn, ids, _pack = library
    cancel = threading.Event()
    seen = []

    def progress(result):
        seen.append(result.visited)
        if result.visited == 3:
            cancel.set()

    first = check_drawn_models(config, STL_LIB, cancel=cancel, on_progress=progress, in_process=True)

    assert not first.finished and first.visited == 3
    assert len(_verdicts(conn)) == 3
    assert "Stopped after 3 of 8 models; what it checked is kept, and Check them checks the rest." in first.summary()
    assert model_checks.to_check(conn, STL_LIB) == 5
    second = check_drawn_models(config, STL_LIB, in_process=True)
    assert second.finished and second.total == 5 and len(_verdicts(conn)) == 8


def test_a_file_changed_or_gone_since_the_library_was_read_is_left(library):
    config, conn, ids, pack = library
    (pack / "sound.stl").write_bytes((pack / "sound.stl").read_bytes() + b"\0" * 50)
    (pack / "model.obj").unlink()

    result = check_drawn_models(config, STL_LIB, in_process=True)

    verdicts = _verdicts(conn)
    assert ids["sound.stl"] not in verdicts and ids["model.obj"] not in verdicts
    assert result.changed == 1 and result.gone == 1
    summary = result.summary()
    assert "1 file had changed since the library was read, and will be checked when it is read again." in summary
    assert "1 file was no longer there." in summary


def _passed(conn) -> dict[int, str]:
    return dict(conn.execute("SELECT model_id, reason FROM model_checks_passed").fetchall())


def test_a_file_passed_over_is_not_asked_for_again_until_the_library_is_read_again(library):
    """Reported: after Check them on stl_lib the page went on saying "1
    model was drawn before files were checked", and every press passed
    over the same changed file again."""
    config, conn, ids, pack = library
    (pack / "sound.stl").write_bytes((pack / "sound.stl").read_bytes() + b"\0" * 50)
    (pack / "model.obj").unlink()

    first = check_drawn_models(config, STL_LIB, in_process=True)
    again = check_drawn_models(config, STL_LIB, in_process=True)

    assert (first.changed, first.gone) == (1, 1)
    assert _passed(conn) == {ids["sound.stl"]: "changed", ids["model.obj"]: "gone"}
    assert model_checks.to_check(conn, STL_LIB) == 0
    assert again.total == 0
    assert again.summary() == "Every model drawn in this library had been checked already."


def test_the_next_reading_settles_a_changed_file_and_forgets_a_gone_one(library):
    config, conn, _names, pack = library
    (pack / "sound.stl").write_bytes((pack / "sound.stl").read_bytes() + b"\0" * 50)
    (pack / "model.obj").unlink()
    check_drawn_models(config, STL_LIB, in_process=True)

    _import(config, STL_LIB)

    # The changed file's thumbnail is let go, to be drawn and judged as it
    # is drawn; the gone one's row is forgotten. Neither is counted.
    assert model_checks.to_check(conn, STL_LIB) == 0
    assert "model.obj" not in _ids(conn)


def test_what_the_check_could_not_read_is_offered_again_after_a_reading(library):
    config, conn, ids, _pack = library
    size = conn.execute("SELECT size_bytes FROM models WHERE id = ?", (ids["model.obj"],)).fetchone()[0]
    small = config.__class__(**{**config.__dict__, "max_model_bytes": size})
    check_drawn_models(small, STL_LIB, in_process=True)
    assert _passed(conn) == {ids["model.obj"]: "too_large"}
    assert model_checks.to_check(conn, STL_LIB) == 0

    _import(config, STL_LIB)

    # Offered again, and read by the reading's own Corrupted files
    # stage.
    assert ids["model.obj"] in _verdicts(conn)
    assert model_checks.to_check(conn, STL_LIB) == 0
    assert check_drawn_models(config, STL_LIB, in_process=True).total == 0


def test_one_passed_over_is_written_only_while_the_model_is_the_file_listed(library):
    _config_, conn, ids, _pack = library
    conn.execute("UPDATE models SET size_bytes = size_bytes + 1 WHERE id = ?", (ids["sound.stl"],))

    with conn:
        written = library_db.record_passed_over(conn, ids["sound.stl"], 100, "changed", 1)

    assert not written and _passed(conn) == {}


def test_a_verdict_is_kept_only_while_the_model_is_the_file_read(library):
    """A reading that found the file changed let go of its pictures and
    its verdict while the job read it: what the job read describes no
    file the library holds."""
    _config_, conn, ids, _pack = library
    conn.execute("UPDATE models SET size_bytes = size_bytes + 1 WHERE id = ?", (ids["sound.stl"],))

    with conn:
        written = library_db.record_reading(conn, ids["sound.stl"], 100, SOUND)

    assert not written and ids["sound.stl"] not in _verdicts(conn)


def test_an_obj_too_large_for_one_render_is_not_read(library):
    config, conn, ids, _pack = library
    size = conn.execute("SELECT size_bytes FROM models WHERE id = ?", (ids["model.obj"],)).fetchone()[0]
    small = config.__class__(**{**config.__dict__, "max_model_bytes": size})

    result = check_drawn_models(small, STL_LIB, in_process=True)

    assert ids["model.obj"] not in _verdicts(conn)
    assert result.too_large == 1 and "1 file is too large to read here." in result.summary()


def test_a_model_refused_for_its_size_was_never_drawn(library):
    """The backfill refuses a model over the render limit unread: it is
    not one drawn before files were checked."""
    _config_, conn, ids, _pack = library
    conn.execute(
        "UPDATE thumbnail_failures SET reason = 'too_large' WHERE model_id = ?", (ids["cut.stl"],)
    )
    conn.commit()

    assert model_checks.to_check(conn, STL_LIB) == 7


def test_a_library_that_is_not_there_is_refused(library):
    config, _conn_, _ids, _pack = library
    stl_lib = config.stl_out_path
    stl_lib.rename(stl_lib.with_name("stl_lib-elsewhere"))
    stl_lib.mkdir()

    with pytest.raises(CheckRefused, match="is not there"):
        check_drawn_models(config, STL_LIB, in_process=True)


def _share_drops_after(config, visited: int):
    """on_progress that takes the library away once `visited` models are
    read, as an unmounted share does: its folder emptied, the mount point
    left. The library comes back through what it returns."""
    stl_lib = config.stl_out_path
    away = stl_lib.with_name("stl_lib-away")

    def progress(result):
        if result.visited >= visited and not away.exists():
            stl_lib.rename(away)
            stl_lib.mkdir()

    def back():
        stl_lib.rmdir()
        away.rename(stl_lib)

    return progress, back


def test_a_library_that_goes_away_part_way_stops_the_check_and_keeps_what_it_read(library):
    """The share dropped after the third read, and the other five were
    recorded as gone, left out of the count until the library was
    imported again, and never read."""
    config, conn, _ids, _pack = library
    progress, back = _share_drops_after(config, 3)

    with pytest.raises(CheckRefused) as refused:
        check_drawn_models(config, STL_LIB, on_progress=progress, in_process=True)

    message = str(refused.value)
    assert message.startswith("Stopped after 3 of 8 models: “stl_lib” is not there (")
    assert "Is the share mounted?), so nothing in it is read." in message
    assert "What it checked is kept, and Check them checks the rest once the library is back." in message
    assert len(_verdicts(conn)) == 3 and _passed(conn) == {}
    back()
    assert model_checks.to_check(conn, STL_LIB) == 5
    again = check_drawn_models(config, STL_LIB, in_process=True)
    assert again.finished and again.total == 5 and again.gone == 0 and len(_verdicts(conn)) == 8


def test_the_reads_in_hand_when_the_library_goes_write_nothing(library):
    """Four readers in workers, as on the server: what was in hand when
    the library went is left, read next time."""
    config, conn, _ids, _pack = library
    progress, back = _share_drops_after(config, 1)

    with pytest.raises(CheckRefused, match=r"^Stopped after (\d) of 8 models: “stl_lib” is not there") as refused:
        check_drawn_models(config, STL_LIB, on_progress=progress)

    stopped_after = int(str(refused.value).split()[2])
    assert len(_verdicts(conn)) == stopped_after and _passed(conn) == {}
    back()
    assert model_checks.to_check(conn, STL_LIB) == 8 - stopped_after


def test_one_file_gone_from_a_library_still_there_is_passed_over(library):
    config, conn, ids, pack = library
    (pack / "model.obj").unlink()

    result = check_drawn_models(config, STL_LIB, in_process=True)

    assert result.finished and result.gone == 1
    assert _passed(conn) == {ids["model.obj"]: "gone"}


def test_a_model_whose_file_changed_is_offered_again_once_drawn(library):
    """Passed over as changed, then drawn again from its new bytes and
    judged nothing - its drawing failed, as a file the renderer cannot
    read fails: the record of having been passed over kept it from the
    count until the library was imported again, and only the check would
    have read it."""
    config, conn, ids, pack = library
    (pack / "sound.stl").write_bytes((pack / "sound.stl").read_bytes() + b"\0" * 50)
    check_drawn_models(config, STL_LIB, in_process=True)
    assert _passed(conn) == {ids["sound.stl"]: "changed"}
    pack_id = conn.execute("SELECT pack_id FROM models WHERE id = ?", (ids["sound.stl"],)).fetchone()[0]

    library_db.model_file_changed(conn, pack_id, "sound.stl", (pack / "sound.stl").stat().st_size)
    _draw(conn, ids["sound.stl"], "failure", AFTER)
    conn.commit()

    assert _passed(conn) == {}
    assert model_checks.to_check(conn, STL_LIB) == 1


def test_it_reads_in_a_worker(library):
    """The server's process never reads a file: one taking a reader's
    memory or crashing it costs a worker."""
    config, conn, _ids, _pack = library

    result = check_drawn_models(config, STL_LIB)

    assert result.finished and result.visited == 8 and result.corrupted == 3


def test_the_rows_it_reads_are_counted_from_the_thumbnails(library):
    """68 ms at the target library through the thumbnails' index, 280
    from its models: the query's plan says which."""
    _config_, conn, _ids, _pack = library
    plan = " ".join(
        row[3]
        for row in conn.execute(
            "EXPLAIN QUERY PLAN " + model_checks.library_db.checks._to_check("COUNT(*)", ("stl",)),
            (STL_LIB, "stl", 1),
        )
    )

    assert "idx_thumbnails_present" in plan
    assert "SCAN m" not in plan


# --- the Libraries page -------------------------------------------------------


@pytest.fixture
def admin(library):
    config, conn, _ids, _pack = library
    client = _client(config, conn)
    yield client
    client.__exit__(None, None, None)


def _csrf(page: str) -> str:
    return page.split('name="csrf_token" value="', 1)[1].split('"', 1)[0]


def _row(page: str) -> str:
    """The corrupted files' row on the Libraries page."""
    return page.split("import-checks-corrupted", 1)[1].split("</table>", 1)[0]


def _wait(client):
    runner = client.app.state.import_jobs
    deadline = time.time() + 30
    while runner.current is None or runner.current.status == "running":
        assert time.time() < deadline
        time.sleep(0.02)
    return runner.current


def test_the_import_page_offers_to_check_them(admin):
    page = _flat(admin.get(f"/admin/libraries?library={STL_LIB}").text)

    assert "No corrupted files found." in page
    line = _row(page)
    assert "8 models were drawn before files were checked." in line
    assert ">Check them</button>" in line and "disabled" not in line
    # A row of its own under the checks.
    assert page.index(">Names Windows cannot open</th>") < page.index("import-checks-corrupted")


def test_check_them_runs_the_job_and_the_page_draws_it(admin, library):
    page = admin.get(f"/admin/libraries?library={STL_LIB}").text

    pressed = admin.post(
        f"/admin/libraries/{STL_LIB}/corrupted/check", data={"csrf_token": _csrf(page)}, follow_redirects=False
    )

    assert pressed.status_code == 303 and pressed.headers["location"] == f"/admin/libraries?library={STL_LIB}"
    job = _wait(admin)
    assert job.status == "succeeded", job.error
    done = _flat(admin.get(f"/admin/libraries?library={STL_LIB}").text)
    # How it ended is the progress control's; the row says what it found.
    assert "Checked 8 models.<br>3 of them, in 1 pack, are corrupted." in _flat(admin.get("/activity/panel").text)
    assert "3 files in 1 pack are corrupted: <a href=" in done
    assert "Check them</button>" not in done  # nothing is left to check


def test_a_check_the_library_left_ends_as_a_failure_that_says_so(admin, library, monkeypatch):
    """On the page: the job fails, as a refusal at the start does, and
    the panel says how far it got and why."""
    config, conn, _ids, _pack = library
    progress, back = _share_drops_after(config, 3)
    real = model_checks._check

    def dropping(conn_, config_, models, readers, result, on_progress, *rest):
        def both(checked):
            on_progress(checked)
            progress(checked)

        return real(conn_, config_, models, readers, result, both, *rest)

    monkeypatch.setattr(model_checks, "_check", dropping)
    reader = model_checks._Reader
    monkeypatch.setattr(
        model_checks,
        "_Reader",
        lambda in_process, cancel=None, halted=None, work=None: reader(True, cancel, halted, work),
    )
    # One reader, in turn: four would have read past the drop already.
    monkeypatch.setattr(model_checks, "READERS", 1)
    page = admin.get(f"/admin/libraries?library={STL_LIB}").text

    admin.post(f"/admin/libraries/{STL_LIB}/corrupted/check", data={"csrf_token": _csrf(page)})
    job = _wait(admin)
    back()

    assert job.status == "failed"
    assert job.error.startswith("Stopped after 3 of 8 models: “stl_lib” is not there (")
    panel = _flat(admin.get("/activity/panel").text)
    assert "Stopped after 3 of 8 models: “stl_lib” is not there (" in panel
    assert "What it checked is kept, and Check them checks the rest once the library is back." in panel
    assert model_checks.to_check(conn, STL_LIB) == 5


def test_the_line_goes_once_only_files_it_cannot_check_are_left(admin, library):
    _config_, _conn_, _ids_, pack = library
    (pack / "sound.stl").write_bytes((pack / "sound.stl").read_bytes() + b"\0" * 50)
    page = admin.get(f"/admin/libraries?library={STL_LIB}").text

    admin.post(f"/admin/libraries/{STL_LIB}/corrupted/check", data={"csrf_token": _csrf(page)})
    job = _wait(admin)

    done = _flat(admin.get(f"/admin/libraries?library={STL_LIB}").text)
    assert job.status == "succeeded", job.error
    assert "1 file had changed since the library was read" in _flat(admin.get("/activity/panel").text)
    assert "Check them</button>" not in done and "drawn before files were checked." not in done


def test_while_the_slot_is_busy_the_button_waits(admin, library, monkeypatch):
    release = threading.Event()
    runner = admin.app.state.import_jobs
    runner.start("something_else", lambda cancel: release.wait(10) and "", payload=ForLibrary(STL_LIB, "stl_lib"))
    try:
        page = _flat(admin.get(f"/admin/libraries?library={STL_LIB}").text)
    finally:
        release.set()
        _wait(admin)

    assert "disabled" in _row(page)


def test_the_running_check_is_drawn_and_its_line_waits(admin, library, monkeypatch):
    """While it runs, its panel says how far it has got, and the line
    with the button is the panel's."""
    started, release = threading.Event(), threading.Event()
    real = model_checks._read_one

    def slow(*args):
        started.set()
        release.wait(10)
        return real(*args)

    monkeypatch.setattr(model_checks, "_read_one", slow)
    reader = model_checks._Reader
    monkeypatch.setattr(
        model_checks,
        "_Reader",
        lambda in_process, cancel=None, halted=None, work=None: reader(True, cancel, halted, work),
    )
    page = admin.get(f"/admin/libraries?library={STL_LIB}").text
    admin.post(f"/admin/libraries/{STL_LIB}/corrupted/check", data={"csrf_token": _csrf(page)})
    try:
        assert started.wait(10)
        running = _flat(admin.get(f"/admin/libraries?library={STL_LIB}").text)
        panel = _flat(admin.get("/activity/panel").text)
    finally:
        release.set()
        _wait(admin)

    assert "Checking the models drawn before files were checked…" in _row(running)
    assert "Check them</button>" not in running
    # Stop is the progress control's.
    assert ">Stop</button>" in panel
    assert "Checking its models" in running  # the tab


_READ_HANG_HOOK = """
import os
import time

target = os.environ.get("OMNICHEST_TEST_HANG_READ_ON")
if target:
    from omnichest3d.rendering import model_reading

    _real = model_reading.read_model
    mark = os.environ.get("OMNICHEST_TEST_HANG_MARK")

    def _hang_instead(path, ext):
        if os.path.basename(path) == target:
            if mark:
                open(mark, "w").write("hanging")
            while True:
                time.sleep(60)
        return _real(path, ext)

    model_reading.read_model = _hang_instead
"""


def _arm_read_hang(tmp_path, monkeypatch, name: str):
    """The spawned reader hangs for ever on the model named, through the
    sitecustomize hook the backfill's tests use; the path returned appears
    once the hang has begun."""
    hook_dir = tmp_path / "read_hang_hook"
    hook_dir.mkdir()
    (hook_dir / "sitecustomize.py").write_text(_READ_HANG_HOOK)
    mark = tmp_path / "hanging.txt"
    monkeypatch.setenv("PYTHONPATH", str(hook_dir))
    monkeypatch.setenv("OMNICHEST_TEST_HANG_READ_ON", name)
    monkeypatch.setenv("OMNICHEST_TEST_HANG_MARK", str(mark))
    return mark


def _check_in_a_thread(config, **kwargs):
    done: dict[str, object] = {}

    def run():
        done["result"] = check_drawn_models(config, STL_LIB, **kwargs)

    thread = threading.Thread(target=run, daemon=True)
    thread.start()
    return thread, done


def test_a_read_s_time_limit_is_the_render_s_per_mb_of_mesh():
    """The same clock as a render, by the mesh a file holds - a 26 MB
    Blend 34 minutes, not the memory weight's 3.4 hours."""
    assert model_checks.read_time_limit(26_000_000, "blend") == pytest.approx(600 + 286 * 5)
    assert model_checks.read_time_limit(100_000_000, "stl") == 600 + 100 * 5


def test_a_file_the_reader_hangs_on_is_passed_over_once_its_time_is_up(library, tmp_path, monkeypatch, caplog):
    """The reader waited on a file for ever; now it has the backfill's
    clock, its worker is killed, and the file is passed over as unreadable
    while the rest are judged."""
    import logging

    config, conn, ids, _pack = library
    _arm_read_hang(tmp_path, monkeypatch, "sound.stl")
    monkeypatch.setattr(model_checks, "RENDER_TIME_FLOOR_SECONDS", 2.0)
    monkeypatch.setattr(model_checks, "RENDER_SECONDS_PER_MB", 0.0)

    with caplog.at_level(logging.WARNING, logger="omnichest3d.execution.model_checks"):
        thread, done = _check_in_a_thread(config)
        thread.join(120)

    assert not thread.is_alive(), "the check never ended"
    result = done["result"]
    assert result.finished and result.visited == 8
    assert _passed(conn)[ids["sound.stl"]] == "unreadable"
    assert ids["damaged.stl"] in _verdicts(conn) and ids["sound.stl"] not in _verdicts(conn)
    assert any("not read within 2 seconds, its worker killed" in r.getMessage() for r in caplog.records)


def test_a_stop_reaches_the_file_being_read(library, tmp_path, monkeypatch):
    """A Stop was honoured between files only."""
    config, conn, ids, _pack = library
    mark = _arm_read_hang(tmp_path, monkeypatch, "sound.stl")
    cancel = threading.Event()

    thread, done = _check_in_a_thread(config, cancel=cancel)
    deadline = time.monotonic() + 120
    while not mark.exists() and time.monotonic() < deadline and thread.is_alive():
        time.sleep(0.1)
    assert mark.exists(), "the reader never reached the hanging file"
    cancel.set()
    thread.join(30)

    assert not thread.is_alive(), "the Stop did not reach the file being read"
    assert done["result"].finished is False
    assert ids["sound.stl"] not in _passed(conn) and ids["sound.stl"] not in _verdicts(conn)


def test_an_img_folder_that_held_only_a_corrupted_model_s_preview_goes_with_it(library):
    """The removal takes the `_img_` it empties, never the pack's own
    folder."""
    config, conn, ids, pack = library
    img = pack / "_img_"
    img.mkdir()
    (img / "damaged.jpg").write_bytes(b"\xff\xd8\xff\xe0 drawn")

    result = check_drawn_models(config, STL_LIB, in_process=True)

    assert result.previews_removed == 1
    assert not img.exists() and pack.is_dir()


def test_check_them_removes_the_preview_the_tool_wrote_of_a_corrupted_model(library, caplog):
    """A corrupted model has no preview, in the tool or on disk. The
    `_img_` picture this tool drew of a file found corrupted is its sound
    part, which looks whole in Explorer; Check them takes it once it has
    read. A sound model's, and a picture the archive brought, stay."""
    import logging

    config, conn, ids, pack = library
    img = pack / "_img_"
    img.mkdir()
    for name in ("damaged", "cut", "sound", "damaged-new"):
        (img / f"{name}.jpg").write_bytes(b"\xff\xd8\xff\xe0 drawn")
    pack_id = conn.execute("SELECT pack_id FROM models WHERE id = ?", (ids["damaged.stl"],)).fetchone()[0]
    with conn:
        library_db.record_pack_original_images(conn, pack_id, ["_img_/damaged-new.jpg"])

    with caplog.at_level(logging.INFO, logger="omnichest3d.deletions"):
        result = check_drawn_models(config, STL_LIB, in_process=True)

    assert not (img / "damaged.jpg").exists() and not (img / "cut.jpg").exists()
    assert (img / "sound.jpg").is_file() and (img / "damaged-new.jpg").is_file()
    assert result.previews_removed == 2
    assert "2 previews drawn of a corrupted model were removed from the share." in result.summary()
    assert any(r.getMessage().startswith("Check them is deleting _img_/damaged.jpg") for r in caplog.records)
