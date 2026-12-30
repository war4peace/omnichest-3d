"""Fixtures for the 3D viewer's browser tests.

Deliberately outside tests/unit, so scripts/check.sh and CI never touch a
browser. The suite runs only where Playwright and a Chromium are
installed, and there it is real: a live uvicorn server, a real WebGL
context through SwiftShader, and a pixel read back off the canvas.
"""

from __future__ import annotations

import io
import json
import socket
import threading
import time

import numpy as np
import pytest
import uvicorn
from stl import mesh as stl_mesh

from omnichest3d import library_db
from omnichest3d.config import Config
from omnichest3d.execution.pack_scan import scan_pack
from omnichest3d.execution.run_state import UnitRecord
from omnichest3d.webui import helper_dist
from omnichest3d.webui.app import create_app

sync_api = pytest.importorskip("playwright.sync_api")

# A GPU-less machine has no hardware WebGL; these turn on SwiftShader, the
# software rasteriser, so a headless Chromium can still draw.
_CHROMIUM_ARGS = ["--use-angle=swiftshader", "--enable-unsafe-swiftshader", "--ignore-gpu-blocklist"]


_CORNERS = np.array(
    [[0, 0, 0], [1, 0, 0], [1, 1, 0], [0, 1, 0], [0, 0, 1], [1, 0, 1], [1, 1, 1], [0, 1, 1]],
    dtype=np.float32,
)
_FACES = np.array(
    [[0, 3, 1], [1, 3, 2], [0, 4, 7], [0, 7, 3], [4, 5, 6], [4, 6, 7],
     [5, 1, 2], [5, 2, 6], [2, 3, 6], [3, 7, 6], [0, 1, 5], [0, 5, 4]]
)


def _cube_stl_bytes(ascii: bool = False) -> bytes:
    cube = stl_mesh.Mesh(np.zeros(len(_FACES), dtype=stl_mesh.Mesh.dtype))
    cube.vectors[:] = _CORNERS[_FACES]
    buffer = io.BytesIO()
    cube.save("cube.stl", fh=buffer, mode=1 if ascii else 2)
    return buffer.getvalue()


def _big_stl_bytes(cubes: int = 170_000) -> bytes:
    """A line of unit cubes as one binary STL. 170,000 cubes is 2,040,000
    triangles (~102 MB) - deliberately over SMOOTH_SHADING_MAX_TRIANGLES,
    so the parse is long enough to observe the page staying responsive and
    the model shades flat with no main-thread creasing to muddy the
    timing. It is a valid, finite mesh, which is all the parse test needs."""
    tri = _CORNERS[_FACES]  # (12, 3, 3)
    offsets = (np.arange(cubes, dtype=np.float32) * 2.0)[:, None, None, None] * np.array([1, 0, 0], np.float32)
    all_tris = (tri[None] + offsets).reshape(-1, 3, 3).astype(np.float32)
    mesh = stl_mesh.Mesh(np.zeros(len(all_tris), dtype=stl_mesh.Mesh.dtype))
    mesh.vectors[:] = all_tris
    buffer = io.BytesIO()
    mesh.save("big.stl", fh=buffer, mode=2)
    return buffer.getvalue()


def _bar_stl_bytes() -> bytes:
    """A 1x1x6 bar (tall along Z), asymmetric unlike the cube, so a 90°
    turn visibly changes the silhouette - for the orientation test."""
    corners = _CORNERS.copy()
    corners[:, 2] *= 6.0
    bar = stl_mesh.Mesh(np.zeros(len(_FACES), dtype=stl_mesh.Mesh.dtype))
    bar.vectors[:] = corners[_FACES]
    buffer = io.BytesIO()
    bar.save("bar.stl", fh=buffer, mode=2)
    return buffer.getvalue()


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


@pytest.fixture(scope="session")
def browser():
    with sync_api.sync_playwright() as playwright:
        try:
            instance = playwright.chromium.launch(args=_CHROMIUM_ARGS)
        except sync_api.Error:
            pytest.skip("no Chromium: run `python -m playwright install chromium`")
        yield instance
        instance.close()


def _seed(config, tmp_path, filename="cube.stl", data=None, beside=()):
    conn = library_db.connect(config.config_path)
    library_db.initialize_schema(conn)
    dest = tmp_path / "stl_out" / "browser pack"
    dest.mkdir(parents=True)
    (dest / filename).write_bytes(_cube_stl_bytes() if data is None else data)
    for name, content in beside:
        (dest / name).write_bytes(content)
    record = UnitRecord(
        unit_id="unit-browser", display_name="browser pack", kind="single_archive",
        sources=["/stl_dl/x.zip"], destination_path=str(dest), outcome="extracted",
        marketing_strings_db_version=1,
    )
    pack_id = library_db.record_accepted_unit(conn, "run-1", record, scan_pack(dest))
    model_id = library_db.list_models(conn, pack_id)[0]["id"]
    library_db.record_thumbnail(conn, model_id, b"\x89PNG\r\n\x1a\nfake")
    conn.close()
    return pack_id, model_id


def _config(tmp_path, **overrides):
    return Config(
        stl_dl_path=tmp_path / "stl_dl",
        stl_tmp_path=tmp_path / "stl_tmp",
        stl_out_path=tmp_path / "stl_out",
        config_path=tmp_path / "config",
        log_level="WARNING",
        **{"free_space_floor_gb": 50.0, "free_space_safety_margin": 1.15, **overrides},
    )


def _serve(config, app=None):
    """Starts create_app(config) - or `app`, for a test that needs its
    state - on a uvicorn thread; returns (base_url, stop). The test calls
    stop() when done."""
    port = _free_port()
    app = app if app is not None else create_app(config)
    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning"))
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    deadline = time.time() + 15
    while not server.started and time.time() < deadline:
        time.sleep(0.05)
    if not server.started:
        raise RuntimeError("the live server did not start")

    def stop():
        server.should_exit = True
        thread.join(5)

    return f"http://127.0.0.1:{port}", stop


@pytest.fixture
def built_helpers(tmp_path, monkeypatch):
    """All three helpers, as built: a checkout holds none until
    scripts/build-helper.sh has run, and the Computers page offers only
    those it holds."""
    shipped = tmp_path / "shipped"
    for platform, sha in (("windows", "a1"), ("linux", "b2"), ("darwin", "c3")):
        folder = shipped / platform
        folder.mkdir(parents=True)
        (folder / helper_dist.PROGRAM_NAMES[platform]).write_bytes(b"\x00" * 2048)
        info = {"version": "0.1.4+abcdef0", "sha256": sha * 32, "size": 2048, "built_at": "2026-11-29T20:00:00Z"}
        (folder / helper_dist.INFO_NAME).write_text(json.dumps(info))
    monkeypatch.setattr(helper_dist, "HELPER_DIR", shipped)


@pytest.fixture
def live_server(tmp_path, request):
    config = _config(tmp_path, **getattr(request, "param", {}))
    pack_id, model_id = _seed(config, tmp_path)
    base, stop = _serve(config)
    yield base, pack_id, model_id
    stop()


@pytest.fixture
def bar_live_server(tmp_path):
    """A pack whose one model is a tall asymmetric bar, so an orientation turn
    visibly changes the silhouette."""
    config = _config(tmp_path)
    pack_id, model_id = _seed(config, tmp_path, "bar.stl", _bar_stl_bytes())
    base, stop = _serve(config)
    yield base, pack_id, model_id
    stop()


@pytest.fixture
def big_live_server(tmp_path):
    """A pack whose one model is a ~102 MB STL over the smooth-shading cap,
    for the slice-3 responsiveness test."""
    config = _config(tmp_path)
    pack_id, model_id = _seed(config, tmp_path, "big.stl", _big_stl_bytes())
    base, stop = _serve(config)
    yield base, pack_id, model_id
    stop()


@pytest.fixture
def coloured_live_server(tmp_path):
    """A pack whose one model is a Bambu Studio project: a tetrahedron in
    green, two of its faces painted red, one of those only in part."""
    from tests.unit.test_project_colours import _bambu
    from omnichest3d.rendering import project_colours

    config = _config(tmp_path)
    source = _bambu(
        tmp_path / "source.3mf",
        ["#00B040", "#E01818"],
        objects={1: {"filament": 1, "parts": [{"paint": (None, "8", None, "441")}]}},
    )
    pack_id, model_id = _seed(config, tmp_path, "painted.3mf", source.read_bytes())
    conn = library_db.connect(config.config_path)
    with conn:
        library_db.record_project_colours(
            conn, model_id, source.stat().st_size, project_colours.read_project_colours(source)
        )
    conn.close()
    base, stop = _serve(config)
    yield base, pack_id, model_id
    stop()


@pytest.fixture
def cad_live_server(tmp_path):
    """A pack whose one model is a STEP file of two solids side by side, a
    red one and a blue one, with a gray one behind them."""
    from tests.unit.cad_files import Box, step_file

    config = _config(tmp_path)
    boxes = [
        Box((10, 10, 10), colour=(0.8, 0.02, 0.02)),
        Box((10, 10, 10), at=(10, 0, 0), colour=(0.02, 0.05, 0.8)),
        Box((20, 10, 10), at=(0, 10, 0)),
    ]
    pack_id, model_id = _seed(config, tmp_path, "parts.step", step_file(*boxes))
    base, stop = _serve(config)
    yield base, pack_id, model_id
    stop()


@pytest.fixture
def layered_live_server(tmp_path):
    """A pack whose one model is a Bambu Studio project of two parts in one
    place: a green tetrahedron, and a red one a third of its size let into
    its corner, so that three of its sides lie in the green one's."""
    from tests.unit.test_project_colours import _bambu
    from omnichest3d.rendering import project_colours

    config = _config(tmp_path)
    source = _bambu(
        tmp_path / "source.3mf",
        ["#E01818", "#00B040"],
        objects={1: {"filament": 2, "parts": [{}, {"filament": 1, "size": 0.37}]}},
    )
    pack_id, model_id = _seed(config, tmp_path, "inlaid.3mf", source.read_bytes())
    conn = library_db.connect(config.config_path)
    with conn:
        library_db.record_project_colours(
            conn, model_id, source.stat().st_size, project_colours.read_project_colours(source)
        )
    conn.close()
    base, stop = _serve(config)
    yield base, pack_id, model_id
    stop()


@pytest.fixture
def plated_live_server(tmp_path):
    base, pack_id, model_id, plain_id, stop = _plated_server(tmp_path)
    yield base, pack_id, model_id, plain_id
    stop()


@pytest.fixture
def spooled_live_server(tmp_path, fake_spoolman):
    """plated_live_server's packs beside a Spoolman of three filaments."""
    from tests.unit.test_filaments import _filament, _spool

    server = fake_spoolman()
    server.filaments = [
        _filament(1, "Basic Orange", colour="FF7A1A", material="PETG"),
        _filament(2, "Basic Blue", colour="2040E0", material="PLA"),
        _filament(3, "Matte Red", colour="E01818", material="PLA"),
    ]
    server.spools = [_spool(10 + n, filament) for n, filament in enumerate(server.filaments)]
    base, pack_id, model_id, plain_id, stop = _plated_server(tmp_path, spoolman_url=server.url)
    yield base, pack_id, model_id, plain_id
    stop()


def _plated_server(tmp_path, **overrides):
    """A pack with two Bambu Studio projects of two plates. painted.3mf has a
    green object with one red face on plate 1, a blue one on plate 3, and two
    color templates: one orange with no pick for the red, and one of all
    three colors. plain.3mf is of one color. The server's address, the pack's
    id, the painted one's, the plain one's, and what stops the server."""
    from tests.unit.test_project_colours import _bambu
    from omnichest3d.rendering import project_colours

    config = _config(tmp_path, **overrides)
    painted = _bambu(
        tmp_path / "source.3mf",
        ["#00B040", "#E01818", "#2040E0"],
        objects={
            1: {"filament": 1, "parts": [{"paint": (None, None, None, "8")}]},
            2: {"filament": 3, "parts": [{}]},
        },
        plates={1: [1], 2: [], 3: [2]},
    )
    plain = _bambu(
        tmp_path / "plain.3mf",
        ["#00B040"],
        objects={1: {"parts": [{}]}, 2: {"parts": [{}, {}]}},
        plates={1: [1], 2: [2]},
    )
    pack_id, model_id = _seed(
        config, tmp_path, "painted.3mf", painted.read_bytes(), beside=[("plain.3mf", plain.read_bytes())]
    )
    conn = library_db.connect(config.config_path)
    plain_id = conn.execute("SELECT id FROM models WHERE relative_path = 'plain.3mf'").fetchone()[0]
    with conn:
        library_db.record_project_colours(
            conn, model_id, painted.stat().st_size, project_colours.read_project_colours(painted)
        )
    pick = library_db.TemplatePick
    for name, picks in (
        ("Gray", [pick(1, "#00B040", 1, "FF7A1A:1", "Shop", "Orange", "PLA"), pick(2, "#E01818"), pick(3, "#2040E0")]),
        (
            "",
            [
                pick(1, "#00B040", 2, "E01818:1", "Shop", "Red", "PLA"),
                pick(2, "#E01818", 3, "00B040:1", "Shop", "Green", "PLA"),
                pick(3, "#2040E0", 2, "E01818:1", "Shop", "Red", "PLA"),
            ],
        ),
    ):
        library_db.add_colour_template(conn, model_id, name, picks, user_id=None)
    conn.close()
    base, stop = _serve(config)
    return base, pack_id, model_id, plain_id, stop


def _line_stl_bytes(megabytes: int) -> bytes:
    """A binary STL of about `megabytes` MB: small distinct triangles in
    rows of a thousand. Cheap to build at any size, for tests about the
    download rather than the drawing. Rows, not one line: a line of 60 MB
    of them ran to x = 2.4 million, a coordinate no model has, which the
    3D view judges damaged and converts - and this file must reach it as
    it stands."""
    count = megabytes * 1_000_000 // 50
    records = np.zeros(count, dtype=np.dtype([("normal", "<f4", 3), ("v", "<f4", (3, 3)), ("attr", "<u2")]))
    index = np.arange(count)
    x = (index % 1000).astype(np.float32) * 2.0
    y = (index // 1000).astype(np.float32) * 2.0
    records["normal"][:, 2] = 1
    records["v"][:, 0, 0] = x
    records["v"][:, 1, 0] = x + 1
    records["v"][:, 2, 0] = x
    records["v"][:, :, 1] = y[:, None]
    records["v"][:, 2, 1] += 1
    return b"\0" * 80 + count.to_bytes(4, "little") + records.tobytes()


@pytest.fixture
def sized_live_server(tmp_path):
    """One pack holding a 20 MB model and a 60 MB one, either side of the
    50 MB a download closed mid-way is left to finish under. Yields
    (base, pack_id, {stem: model_id})."""
    config = _config(tmp_path)
    conn = library_db.connect(config.config_path)
    library_db.initialize_schema(conn)
    dest = tmp_path / "stl_out" / "sized pack"
    dest.mkdir(parents=True)
    (dest / "small.stl").write_bytes(_line_stl_bytes(20))
    (dest / "large.stl").write_bytes(_line_stl_bytes(60))
    record = UnitRecord(
        unit_id="unit-sized", display_name="sized pack", kind="single_archive",
        sources=["/stl_dl/x.zip"], destination_path=str(dest), outcome="extracted",
        marketing_strings_db_version=1,
    )
    pack_id = library_db.record_accepted_unit(conn, "run-1", record, scan_pack(dest))
    models = {}
    for model in library_db.list_models(conn, pack_id):
        library_db.record_thumbnail(conn, model["id"], b"\x89PNG\r\n\x1a\nfake")
        models[model["relative_path"].removesuffix(".stl")] = model["id"]
    conn.close()
    base, stop = _serve(config)
    yield base, pack_id, models
    stop()


def _precheck_config(tmp_path):
    """A config whose `stl_dl` holds two archives with pictures beside
    them, so a pre-check produces rows that carry notes.

    Two, and with different note counts, because the Notes marker says
    how many there are and "1 note" against "2 notes" is the thing a
    reader uses to tell a plain row from an interesting one. Since the
    picture's own note went, the notes are the naming chain's: Ostrand
    Tower's name typed, and what the rules removed from the Dragon's,
    whose archive has an empty file as well.
    """
    import zipfile

    from omnichest3d.planning import name_overrides
    from omnichest3d.planning.dryrun import run_dry_run

    # A floor of 0: the pre-check parks a unit it cannot find room for,
    # and a parked unit is in a table that has no Notes column at all.
    config = _config(tmp_path, free_space_floor_gb=0.0)
    conn = library_db.connect(config.config_path)
    library_db.initialize_schema(conn)
    conn.close()
    for share in (config.stl_dl_path, config.stl_tmp_path, config.stl_out_path):
        share.mkdir(parents=True, exist_ok=True)
    for name in ("Ostrand Tower", "Dragon_f85c8126fe @Print3DHouse"):
        with zipfile.ZipFile(config.stl_dl_path / f"{name}.zip", "w") as z:
            z.writestr("model.stl", b"solid")
            if name.startswith("Dragon"):
                z.writestr("readme.txt", b"")
        # A real JPEG: the pre-check renders this one into the Cover
        # column, and a file it cannot open would park the row instead.
        from PIL import Image

        Image.new("RGB", (40, 30), (200, 60, 60)).save(config.stl_dl_path / f"{name}.jpg")
    ostrand = next(up.unit for up in run_dry_run(config).unit_plans if up.unit.display_name == "Ostrand Tower")
    name_overrides.set_name(config.config_path, unit_id=ostrand.unit_id, name="Ostrand", source_name="Ostrand Tower")
    return config


@pytest.fixture
def precheck_live_server(tmp_path):
    """A server over _precheck_config's two archives."""
    base, stop = _serve(_precheck_config(tmp_path))
    yield base
    stop()


@pytest.fixture
def precheck_set_live_server(tmp_path):
    """The same two archives, both in the pack set "Middle-earth" - so the
    set's own row carries the Category and Tags boxes."""
    from omnichest3d.planning import pack_sets
    from omnichest3d.planning.dryrun import run_dry_run

    config = _precheck_config(tmp_path)
    for up in run_dry_run(config).unit_plans:
        pack_sets.set_for(
            config.config_path, unit_id=up.unit.unit_id, name="Middle-earth", source_name=up.unit.display_name
        )
    base, stop = _serve(config)
    yield base
    stop()


def login(page, base):
    page.goto(f"{base}/setup")
    page.fill('input[name="display_name"]', "owner")
    page.fill('input[name="password"]', "testpass123")
    page.fill('input[name="confirm_password"]', "testpass123")
    page.click('button[type="submit"]')
    page.wait_for_load_state("networkidle")


def refresh_the_top_bar(page, times: int) -> None:
    """The top bar asking for itself `times` times, each answer in before the
    next, as it does every 3 seconds while a job runs: a swap elsewhere on
    the page, without waiting out the real interval. An answer the same as
    what it shows is a redraw that replaces nothing, so this waits for the
    request to end, not for a new bar."""
    page.evaluate(
        """async (times) => {
          const pause = (ms) => new Promise((done) => setTimeout(done, ms));
          for (let i = 0; i < times; i++) {
            const answered = new Promise((done) => {
              document.addEventListener('htmx:afterRequest', function once(evt) {
                if (evt.detail.elt && evt.detail.elt.id === 'activity') {
                  document.removeEventListener('htmx:afterRequest', once);
                  done();
                }
              });
            });
            htmx.trigger(document.body, 'activity-changed');
            await answered;
            await pause(100);  // past htmx's settle
          }
        }""",
        times,
    )
