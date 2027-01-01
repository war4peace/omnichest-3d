"""A library's statistics page (its growth is test_library_growth.py's, and its packs are
test_library_packs_statistics.py's): what is counted, how a chart is worked out, and the page
and its link. What the Count / Space switch and the pointer do is the stylesheet's and a
script's: tests/browser/test_library_statistics.py.
"""

import random
import re
import shutil
import threading
import time
from concurrent.futures import ThreadPoolExecutor

import pytest
from fastapi.testclient import TestClient

from omnichest3d import library_db, library_folders
from omnichest3d.config import Config
from omnichest3d.execution.reconcile import reconcile_library
from omnichest3d.library_db import statistics
from omnichest3d.library_db.statistics import Total
from omnichest3d.report.render import format_size_rounded
from omnichest3d.webui import library_statistics as page_of
from omnichest3d.webui import routes_admin_libraries
from omnichest3d.webui.app import create_app
from omnichest3d.webui.charts import COLOURS, REST, Part, breakdown, percent
from omnichest3d.webui.shared_count import SharedCount

MB = 10**6


@pytest.fixture
def config(tmp_path):
    for d in ("stl_dl", "stl_tmp", "stl_out", "config"):
        (tmp_path / d).mkdir()
    return Config(
        stl_dl_path=tmp_path / "stl_dl",
        stl_tmp_path=tmp_path / "stl_tmp",
        stl_out_path=tmp_path / "stl_out",
        config_path=tmp_path / "config",
        log_level="INFO",
        free_space_floor_gb=0.0,
        free_space_safety_margin=1.15,
    )


@pytest.fixture
def client(config):
    with TestClient(create_app(config)) as c:
        _post(c, "/setup", display_name="owner", password="testpass123", confirm_password="testpass123")
        yield c


@pytest.fixture
def conn(client, config):
    conn = library_db.connect(config.config_path)
    yield conn
    conn.close()


def _csrf(html: str) -> str:
    return re.search(r'name="csrf_token" value="([^"]+)"', html).group(1)


def _post(client, address: str, **data):
    return client.post(address, data={**data, "csrf_token": _csrf(client.get(address).text)}, follow_redirects=False)


def _pack(
    conn, config, name: str, files: dict[str, int], *, folder_id: int = 1, indexed: bool = True, category="Monsters"
) -> int:
    """A pack of the library, its files {name: size} in the index, and
    its models in both tables, as an import leaves it."""
    folder = config.stl_out_path / category / name
    folder.mkdir(parents=True)
    with conn:
        pack_id = conn.execute(
            "INSERT INTO packs (folder_id, unit_id, display_name, kind, stl_out_path, source_names, run_id, category, "
            "accepted_at) VALUES (?, ?, ?, 'folder', ?, '[]', 'run', ?, '2026-12-12T00:00:00+00:00')",
            (folder_id, name, name, str(folder), category),
        ).lastrowid
    for path, size in files.items():
        if statistics.kind_of_ext(path.rsplit(".", 1)[-1].lower()) == statistics.MODELS:
            library_db.add_model(conn, pack_id, path, path.rsplit(".", 1)[-1].lower(), size)
    if indexed:
        library_db.write_pack_files(
            conn, pack_id, [library_db.IndexedFile(path, size, 1, 1, b"x" * 32) for path, size in files.items()]
        )
        library_db.mark_pack_indexed(conn, pack_id)
    return pack_id


def _finished(jobs) -> None:
    deadline = time.time() + 10
    while time.time() < deadline and (jobs.current is None or jobs.current.status == "running"):
        time.sleep(0.02)
    assert jobs.current.status == "succeeded", jobs.current.error


def _statistics(conn):
    return page_of.library_statistics(conn, library_folders.folder(conn, 1))


def _rows(chart) -> list[tuple[str, str, str, str, str]]:
    return [(row.name, row.count, row.count_share, row.size, row.size_share) for row in chart.rows]


# --- what is counted ---


def test_every_file_is_counted_as_one_of_four_kinds_by_its_extension(conn, config):
    _pack(conn, config, "Dragon", {
        "dragon.STL": 60, "parts/wing.3mf": 20, "img/front.jpg": 5, "img/back.webp": 4,
        "plate.gcode": 7, "readme.txt": 3, "LICENSE": 1, "v1.2/notes": 2, "plate_2.gcode.3mf": 30,
    })

    assert statistics.file_totals(conn, 1) == {
        statistics.MODELS: Total(2, 80),
        statistics.IMAGES: Total(2, 9),
        # A `.gcode.3mf` holds G-code, and no model.
        statistics.PRINT_FILES: Total(2, 37),
        # A folder's dot is no extension.
        statistics.OTHER_FILES: Total(3, 6),
    }


def test_another_librarys_files_and_models_are_not_counted(conn, config, tmp_path):
    other = library_db.add_library_folder(conn, str(tmp_path / "other"), "other", "page")
    _pack(conn, config, "Here", {"a.stl": 10})
    _pack(conn, config, "There", {"b.stl": 1000, "c.obj": 1000}, folder_id=other)

    assert statistics.file_totals(conn, 1)[statistics.MODELS] == Total(1, 10)
    assert statistics.model_totals(conn, 1).by_ext == {"stl": Total(1, 10)}
    assert statistics.model_totals(conn, 1).middle_size == 10


def test_a_model_on_a_limit_is_in_the_group_below_it(conn, config):
    _pack(conn, config, "Sizes", {
        "a.stl": MB, "b.stl": MB + 1, "c.stl": 10 * MB, "d.stl": 10 * MB + 1, "e.stl": 100 * MB, "f.stl": 100 * MB + 1,
    })

    by_size = statistics.model_totals(conn, 1).by_size

    assert [total.count for total in by_size] == [1, 2, 2, 1]
    assert by_size[1] == Total(2, 11 * MB + 1)


@pytest.mark.parametrize("sizes, middle", [([5], 5), ([1, 9], 1), ([1, 5, 9], 5), ([1, 4, 6, 900], 4)])
def test_at_least_half_of_the_models_are_of_the_middle_size_or_smaller(conn, config, sizes, middle):
    _pack(conn, config, "Sizes", {f"{i}.stl": size for i, size in enumerate(sizes)})

    assert statistics.model_totals(conn, 1).middle_size == middle


def test_the_middle_size_is_the_one_a_sort_of_them_all_gives(conn, config):
    """It is looked for in one group of sizes alone: in each of the four,
    at their limits, and with groups empty."""
    limits = [size + more for size in statistics.MODEL_SIZE_LIMITS for more in (0, 1)]
    draw = random.Random(488)
    for turn in range(60):
        few = draw.sample([3, 5, 70_000, *limits, 4 * 10**8], draw.randint(1, 4))
        sizes = [draw.choice(few) for _ in range(draw.randint(1, 9))]
        pack_id = _pack(conn, config, f"Turn {turn}", {f"{i}.stl": size for i, size in enumerate(sizes)})

        assert statistics.model_totals(conn, 1).middle_size == sorted(sizes)[(len(sizes) - 1) // 2], sizes
        library_db.delete_pack(conn, pack_id)
    assert statistics.model_totals(conn, 1).middle_size is None


# --- the sections ---


def test_a_type_is_named_from_1_percent_of_the_models_or_of_their_space(conn, config):
    files = {f"{i}.stl": MB for i in range(996)}
    files |= {"big.blend": 50 * MB, "a.obj": 1, "b.obj": 1, "c.fbx": 1}
    _pack(conn, config, "Many", files)

    stats = _statistics(conn)

    # One .blend in 999 models, and 4.8% of the space.
    assert [row.name for row in stats.types.rows] == [".stl", ".blend", "Others (2 types)"]
    assert [row.colour for row in stats.types.rows] == [1, 2, REST]
    assert stats.types.rows[2].count == "3"
    assert [(other.name, other.count) for other in stats.other_types] == [(".obj", "2"), (".fbx", "1")]
    assert stats.types_line == "4 types, 99.6% of the models are .stl"


def test_no_more_types_are_named_than_there_are_colours(conn, config):
    with_room = ["stl", "obj", "3mf", "fbx", "blend", "lys", "chitubox", "ply", "step", "stp"]
    _pack(conn, config, "Types", {f"{ext}-{i}.{ext}": 10 for n, ext in enumerate(with_room) for i in range(20 - n)})
    held = {ext for ext in with_room if statistics.kind_of_ext(ext) == statistics.MODELS}
    assert len(held) > COLOURS  # or the test tests nothing

    rows = _statistics(conn).types.rows

    assert [row.colour for row in rows] == [*range(1, COLOURS + 1), REST]
    assert rows[-1].name.startswith(f"Others ({len(held) - COLOURS} type")


def test_the_sections_lines_give_their_main_figures(conn, config, monkeypatch):
    _pack(conn, config, "Dragon", {"a.stl": 30 * MB, "b.stl": 10 * MB, "c.jpg": 2 * MB})
    monkeypatch.setattr(page_of, "free_on_share", lambda conn, library: 16_200_000_000_000)

    stats = _statistics(conn)

    assert stats.size_line == "42.0 MB in 3 files, 16.2 TB free on its share"
    assert stats.types_line == "1 type, 100% of the models are .stl"
    assert stats.model_sizes_line == "20.0 MB on average"
    assert stats.middle_model_size == "10.0 MB"
    assert _rows(stats.files) == [
        ("Models", "2", "66.7%", "40.0 MB", "95.2%"),
        ("Images", "1", "33.3%", "2.00 MB", "4.8%"),
        ("Print files", "0", "0%", "0 bytes", "0%"),
        ("Other files", "0", "0%", "0 bytes", "0%"),
    ]


def test_the_room_left_is_not_said_of_a_share_that_is_not_there(conn, config):
    """Where a share is not mounted stands an empty folder, whose room is
    this computer's own disk."""
    _pack(conn, config, "Dragon", {"a.stl": 10})
    assert "free on its share" in _statistics(conn).size_line

    shutil.rmtree(config.stl_out_path / "Monsters")

    assert _statistics(conn).size_line == "10 bytes in 1 file"


# --- a chart ---


@pytest.mark.parametrize("size, said", [
    (0, "0 bytes"), (1, "1 byte"), (999, "999 bytes"), (1000, "1.00 KB"), (8_849_000, "8.85 MB"),
    (9_996_000, "10.0 MB"), (99_960_000, "100 MB"), (888_828_855_028, "889 GB"), (999_600_000, "1.00 GB"),
    (14_736_915_714_530, "14.7 TB"), (1_234_000_000_000_000, "1,234 TB"),
])
def test_a_size_is_said_in_three_figures(size, said):
    assert format_size_rounded(size) == said


@pytest.mark.parametrize("part, whole, said", [
    (0, 10, "0%"), (0, 0, "0%"), (10, 10, "100%"), (1, 3, "33.3%"), (1, 5000, "under 0.1%"), (4999, 5000, "over 99.9%"),
])
def test_a_share_never_says_nothing_or_all_of_a_part_that_is_neither(part, whole, said):
    assert percent(part, whole) == said


def test_a_pies_slices_go_round_once_in_the_tables_order():
    parts = [Part("a", 1, 0, 1), Part("b", 0, 5, 2), Part("c", 1, 5, 3), Part("d", 2, 90, 4)]
    chart = breakdown("Kind", "Files", parts)

    # What holds nothing has no slice, and its row stays.
    assert [(s.row, s.colour) for s in chart.by_count] == [(0, 1), (2, 3), (3, 4)]
    assert [(s.row, s.colour) for s in chart.by_space] == [(1, 2), (2, 3), (3, 4)]
    assert len(chart.rows) == 4
    # From the top, clockwise: a quarter, a quarter and a half.
    assert [s.path for s in chart.by_count] == [
        "M0 0L0.0 -100.0A100 100 0 0 1 100.0 0.0Z",
        "M0 0L100.0 0.0A100 100 0 0 1 0.0 100.0Z",
        "M0 0L0.0 100.0A100 100 0 0 1 -0.0 -100.0Z",
    ]
    assert [s.label for s in chart.by_count] == ["25.0%", "25.0%", "50.0%"]
    # Too narrow for its percentage, and the long way round.
    assert [s.label for s in chart.by_space] == ["", "", "90.0%"]
    assert " 0 1 1 " in chart.by_space[2].path


def test_one_part_alone_is_a_whole_circle():
    (only,) = breakdown("Kind", "Files", [Part("a", 3, 0, 1), Part("b", 0, 0, 2)]).by_count

    assert only.path.count("A") == 2 and only.label == "100%"
    # And where nothing takes any space, that pie has no slices.
    assert breakdown("Kind", "Files", [Part("a", 3, 0, 1)]).by_space == ()


# --- the page and its link ---


def test_an_admin_opens_the_page_with_every_section_closed(client, conn, config):
    _pack(conn, config, "Dragon", {"a.stl": 30 * MB, "c.jpg": 2 * MB})

    response = client.get("/admin/libraries/1/statistics")

    page = response.text
    assert response.status_code == 200
    assert "<title>Statistics for “stl_out” - OmniChest 3D</title>" in page
    assert re.findall(r'<details class="stats-section" id="([^"]+)"([^>]*)>', page) == [
        ("stats-files", ""), ("stats-growth", ""), ("stats-types", ""), ("stats-model-sizes", ""),
        ("stats-packs", ""), ("stats-categories", ""), ("stats-details", ""),
        (
            "stats-repeated-files",
            ' hx-get="/admin/libraries/1/statistics/repeated-files" hx-trigger="load" hx-swap="outerHTML"',
        ),
    ]
    assert page.count('class="chart-pie by-count"') == page.count('class="chart-pie by-space"') == 4
    assert "Half of the models are 30.0 MB or smaller." in page
    assert '<a href="/admin/libraries?library=1">“stl_out” on the Libraries page</a>' in page
    assert "not indexed yet" not in page


@pytest.mark.parametrize("section, counted", [("", "library_statistics"), ("/repeated-files", "repeated_files")])
def test_two_who_open_the_page_at_once_share_one_count(client, conn, config, monkeypatch, section, counted):
    """Each waited for both counts, 5 s instead of 2."""
    _pack(conn, config, "Dragon", {"a.stl": 30 * MB, "c.jpg": 2 * MB})
    real = getattr(routes_admin_libraries, counted)
    counts, begun, go_on = [], threading.Event(), threading.Event()

    def slow(*args):
        counts.append(1)
        begun.set()
        assert go_on.wait(10)
        return real(*args)

    monkeypatch.setattr(routes_admin_libraries, counted, slow)
    shared = client.app.state.statistics_counts
    with ThreadPoolExecutor(2) as pool:
        first = pool.submit(client.get, f"/admin/libraries/1/statistics{section}")
        assert begun.wait(10)
        (running,) = shared._running.values()
        waits, real_wait = threading.Event(), running.done.wait
        monkeypatch.setattr(running.done, "wait", lambda: (waits.set(), real_wait())[1])
        second = pool.submit(client.get, f"/admin/libraries/1/statistics{section}")
        assert waits.wait(10)
        go_on.set()
        answers = [first.result(10), second.result(10)]

    assert counts == [1]
    assert [answer.status_code for answer in answers] == [200, 200]
    # Nothing is kept: the next one counts what the library holds then.
    client.get(f"/admin/libraries/1/statistics{section}")
    assert counts == [1, 1]


def test_a_count_that_fails_is_its_own_callers_to_report():
    shared, begun, go_on = SharedCount(), threading.Event(), threading.Event()

    def fails():
        begun.set()
        assert go_on.wait(10)
        raise OSError("the database is busy")

    with ThreadPoolExecutor(2) as pool:
        first = pool.submit(shared.of, "page", fails)
        assert begun.wait(10)
        second = pool.submit(shared.of, "page", lambda: "counted")
        go_on.set()
        with pytest.raises(OSError, match="busy"):
            first.result(10)
        assert second.result(10) == "counted"
    assert shared.of("page", lambda: "anew") == "anew"


def test_a_library_that_holds_nothing_says_so(client):
    page = client.get("/admin/libraries/1/statistics").text

    assert "No files" in page and "The library holds no files." in page
    assert page.count("The library holds no models.") == 2
    assert page.count("The library holds no packs.") == 3
    assert "chart-pie by-count" not in page


def test_a_pack_not_indexed_is_said_to_be_missing_from_the_files_and_the_sizes(client, conn, config):
    _pack(conn, config, "Read", {"a.stl": 10})
    _pack(conn, config, "Waiting", {"b.stl": 10}, indexed=False)

    page = " ".join(client.get("/admin/libraries/1/statistics").text.split())

    assert (
        "1 pack is not indexed yet, so its files are missing from “Library size”, “Repeated files” "
        "and the packs’ sizes." in page
    )


def test_a_viewer_is_refused_and_an_unknown_library_is_not_found(client, conn):
    assert client.get("/admin/libraries/99/statistics").status_code == 404
    from omnichest3d.webui.auth import hash_password

    user_id = library_db.add_user(conn, "kid", role="viewer")
    library_db.set_user_password_hash(conn, user_id, hash_password("viewerpass123"))
    client.cookies.delete("omnichest_session")
    _post(client, "/login", display_name="kid", password="viewerpass123")

    assert client.get("/admin/libraries/1/statistics").status_code == 403


def test_the_tab_links_to_the_page_once_the_library_has_been_added(client, conn, config):
    link = '<a href="/admin/libraries/1/statistics">Statistics</a>'
    pack = config.stl_out_path / "Monsters" / "Dragon"
    pack.mkdir(parents=True)
    (pack / "Dragon.stl").write_bytes(b"solid dragon" * 20)
    reconcile_library(config)  # what is recorded needs no review
    assert link not in client.get("/admin/libraries").text

    client.post("/admin/libraries", data={"csrf_token": _csrf(client.get("/admin/libraries").text)})
    _finished(client.app.state.import_jobs)
    # The thumbnails after it too: the tab keeps its counts while they run
    # (webui/library_counts.py).
    _finished(client.app.state.thumbnail_backfill_jobs)

    page = " ".join(client.get("/admin/libraries").text.split())
    assert f"holding 1 file. {link}</p>" in page

    # And while it is refreshed, when the tab says how far the index is.
    library_db.start_import(conn, "[]", None, 1)
    page = " ".join(client.get("/admin/libraries").text.split())
    assert "Today:" not in page and f"(1 file). {link}" in page
